"""Tests for the Phase 3 IndexCatalog use case against interface doubles."""

from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO

import pytest

from domain.entities.search import SearchFilter
from domain.entities.track import AudioBuffer, Track
from domain.interfaces.audio_engine import (
    IAudioDecoder,
    IAudioEmbedder,
    IFeatureExtractor,
)
from domain.interfaces.repositories import ITrackRepository
from domain.use_cases import IndexCatalog, IndexProgress
from domain.value_objects.audio_features import (
    BPM,
    AudioFeatures,
    CamelotKey,
    EmbeddingVector,
    TimeRange,
)


class InlineExecutor(concurrent.futures.Executor):
    """Runs submitted work immediately on the calling thread (no pickling)."""

    def submit(  # type: ignore[override]
        self,
        fn: Any,
        /,
        *args: Any,
        **kwargs: Any,
    ) -> concurrent.futures.Future[Any]:
        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        try:
            future.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # mirrors real executor behavior
            future.set_exception(exc)
        return future


class FakeTrackRepository(ITrackRepository):
    """In-memory track store with failure counters."""

    def __init__(self, tracks: Sequence[Track] = ()) -> None:
        self._tracks: dict[str, Track] = {track.id: track for track in tracks}
        self.failures: dict[str, int] = {}
        self.upsert_batches: list[Sequence[Track]] = []
        self.muq_batches: list[Sequence[Any]] = []

    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        self.upsert_batches.append(tuple(tracks))
        for track in tracks:
            self._tracks[track.id] = track
        return len(tracks)

    async def upsert_muq_many(self, items: Sequence[Any]) -> int:
        self.muq_batches.append(tuple(items))
        hydrated_batch: list[Track] = []
        for item in items:
            track = self._tracks.get(item.track_id)
            if track is None:
                continue
            updated = replace(
                track,
                bpm=BPM(item.bpm) if item.bpm is not None else track.bpm,
                key=CamelotKey(item.camelot_key)
                if item.camelot_key is not None
                else track.key,
                genre=item.genre if item.genre is not None else track.genre,
                embedding=item.mulan_vector
                if item.mulan_vector is not None
                else track.embedding,
                embed_source=(
                    "local_core"
                    if track.embed_source == "local_core"
                    else item.embed_source
                ),
                muq_embed_source=(
                    "local_core"
                    if track.muq_embed_source == "local_core"
                    else item.embed_source
                ),
                muq_mulan_embedded=track.muq_mulan_embedded
                or item.mulan_vector is not None,
                muq_large_embedded=track.muq_large_embedded
                or item.large_vector is not None,
                is_embedded=True,
            )
            self._tracks[item.track_id] = updated
            hydrated_batch.append(updated)
        if hydrated_batch:
            self.upsert_batches.append(tuple(hydrated_batch))
        return len(hydrated_batch)

    async def count_muq_mulan_embedded(self) -> int:
        return sum(1 for track in self._tracks.values() if track.muq_mulan_embedded)

    async def count_muq_pending(
        self, max_failures: int = 3, exclude_local_path: bool = False
    ) -> int:
        return sum(
            1
            for track in self._tracks.values()
            if (not track.muq_mulan_embedded or not track.muq_large_embedded)
            and (not exclude_local_path or not track.local_path)
            and self.failures.get(track.id, 0) < max_failures
        )

    async def get_muq_pending_ids(
        self,
        limit: int = 500,
        max_failures: int = 3,
        local_first: bool = True,
        exclude_local_path: bool = False,
    ) -> tuple[str, ...]:
        pending = [
            track
            for track in self._tracks.values()
            if (not track.muq_mulan_embedded or not track.muq_large_embedded)
            and (not exclude_local_path or not track.local_path)
            and self.failures.get(track.id, 0) < max_failures
        ]
        if local_first:
            pending.sort(key=lambda t: (0 if t.local_path else 1, t.id))
        return tuple(t.id for t in pending[: max(0, limit)])

    async def get_by_id(self, track_id: str) -> Track | None:
        return self._tracks.get(track_id)

    async def get_by_external_id(self, source: str, external_id: str) -> Track | None:
        return next(
            (
                track
                for track in self._tracks.values()
                if track.source == source and track.external_id == external_id
            ),
            None,
        )

    async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
        return [self._tracks[key] for key in track_ids if key in self._tracks]

    async def find_similar(
        self, embedding: EmbeddingVector, search_filter: SearchFilter
    ) -> Sequence[Any]:
        return ()

    async def find_by_filter(self, search_filter: SearchFilter) -> Sequence[Track]:
        return ()

    async def search_tracks(self, query: str, limit: int = 30) -> Sequence[Track]:
        needle = query.strip().casefold()
        if not needle or limit <= 0:
            return ()
        hits = [
            track
            for track in self._tracks.values()
            if needle in track.title.casefold() or needle in track.artist.casefold()
        ]
        return hits[:limit]

    async def mark_heard(self, track_id: str) -> None:
        return None

    async def set_heard(self, track_id: str, heard: bool) -> None:
        return None

    async def get_heard_ids(self) -> frozenset[str]:
        return frozenset()

    async def count(self) -> int:
        return len(self._tracks)

    async def count_embedded(self) -> int:
        return sum(1 for track in self._tracks.values() if track.embedding is not None)

    async def list_unembedded(
        self, limit: int = 100, *, max_failures: int = 3
    ) -> Sequence[Track]:
        selected = [
            track
            for track in self._tracks.values()
            if track.embedding is None
            and track.preview_url is not None
            and self.failures.get(track.id, 0) < max_failures
        ]
        return selected[: max(0, limit)]

    async def list_embedded(
        self, limit: int = 20, *, offset: int = 0
    ) -> Sequence[Track]:
        embedded = [
            track for track in self._tracks.values() if track.embedding is not None
        ]
        return embedded[offset : offset + max(0, limit)]

    async def mark_index_failed(self, track_id: str) -> None:
        self.failures[track_id] = self.failures.get(track_id, 0) + 1

    async def list_reindexable(
        self, limit: int = 100, *, max_failures: int = 3
    ) -> Sequence[Track]:
        selected = [
            track
            for track in self._tracks.values()
            if track.preview_url is not None
            and self.failures.get(track.id, 0) < max_failures
        ]
        return selected[: max(0, limit)]

    async def reset_embeddings(self, engine: str = "all") -> int:
        del engine
        cleared = sum(1 for track in self._tracks.values() if track.embedding)
        for track_id, track in self._tracks.items():
            if track.embedding is not None:
                self._tracks[track_id] = replace(track, embedding=None)
            self.failures[track_id] = 0
        return cleared


class FailingUpsertRepository(FakeTrackRepository):
    """Simulates LanceDB/SQLite persistence blowing up on every flush."""

    def __init__(self, tracks: Sequence[Track] = ()) -> None:
        super().__init__(tracks)
        self.marked_failed: list[str] = []

    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        raise RuntimeError("LanceDB write failed")

    async def upsert_muq_many(self, items: Sequence[Any]) -> int:
        raise RuntimeError("LanceDB write failed")

    async def mark_index_failed(self, track_id: str) -> None:
        self.marked_failed.append(track_id)
        await super().mark_index_failed(track_id)


class FakeDecoder(IAudioDecoder):
    """Returns one buffer per URL; configured URLs raise instead."""

    def __init__(
        self,
        *,
        failures: dict[str, Exception] | None = None,
        delay_seconds: float = 0.0,
    ) -> None:
        self.failures = failures or {}
        self.delay_seconds = delay_seconds
        self.decoded_urls: list[str] = []

    async def decode(
        self, source: BinaryIO, *, sample_rate: int = 48_000, channels: int = 1
    ) -> AudioBuffer:
        return AudioBuffer(pcm_bytes=b"\x00\x00\x00\x00", sample_rate=sample_rate)

    async def decode_url(
        self, url: str, *, sample_rate: int = 48_000, channels: int = 1
    ) -> AudioBuffer:
        self.decoded_urls.append(url)
        failure = self.failures.get(url)
        if failure is not None:
            raise failure
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        return AudioBuffer(pcm_bytes=bytes(24), sample_rate=sample_rate)

    async def decode_segment(
        self,
        path: Path,
        time_range: Any,
        *,
        sample_rate: int = 48_000,
        channels: int = 1,
    ) -> AudioBuffer:
        raise NotImplementedError


class FakeExtractor(IFeatureExtractor):
    """Deterministic features for every buffer."""

    def __init__(self, *, bpm: float = 126.0, key: str = "8A") -> None:
        self.bpm = bpm
        self.key = key
        self.extracted = 0

    def extract(self, audio: AudioBuffer) -> AudioFeatures:
        self.extracted += 1
        return AudioFeatures(bpm=BPM(self.bpm), key=CamelotKey(self.key))


class FakeEmbedder(IAudioEmbedder):
    """Records batch sizes and returns one fixed vector per input."""

    def __init__(self) -> None:
        self.batch_sizes: list[int] = []

    @property
    def model_id(self) -> str:
        return "fake-clap"

    @property
    def embedding_dimension(self) -> int:
        return 2

    def embed(self, audio: AudioBuffer) -> EmbeddingVector:
        return self.embed_batch([audio])[0]

    def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
        self.batch_sizes.append(len(audios))
        return [EmbeddingVector(values=(1.0, 0.0), dimension=2) for _ in audios]


def make_track(number: int, *, preview_url: str | None = "") -> Track:
    # An *unset* preview_url (empty default) generates the canonical URL;
    # passing None explicitly creates a track without a preview.
    resolved_url = (
        f"https://example.test/preview-{number}.m4a"
        if preview_url == ""
        else preview_url
    )
    return Track(
        id=f"track-{number}",
        title=f"Title {number}",
        artist=f"Artist {number % 3}",
        preview_url=resolved_url,
        source="itunes",
        external_id=str(number),
    )


async def test_indexes_every_pending_track() -> None:
    repository = FakeTrackRepository([make_track(i) for i in range(5)])
    decoder = FakeDecoder()
    embedder = FakeEmbedder()
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=embedder,
        cpu_executor=InlineExecutor(),
    )

    result = await use_case.execute(batch_size=2)

    assert result.processed == 5
    assert result.failed == 0
    assert result.embedded_total == 5
    assert len(decoder.decoded_urls) == 5
    # Every track was persisted with features and an embedding attached.
    persisted = [track for batch in repository.upsert_batches for track in batch]
    assert {track.id for track in persisted} == {f"track-{i}" for i in range(5)}
    for track in persisted:
        assert track.embedding is not None
        assert track.bpm == BPM(126.0)
        assert track.key == CamelotKey("8A")


async def test_respects_limit() -> None:
    repository = FakeTrackRepository([make_track(i) for i in range(8)])
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    result = await use_case.execute(limit=3)

    assert result.processed == 3
    assert await repository.count_embedded() == 3


async def test_failed_preview_marks_track_and_continues() -> None:
    tracks = [make_track(i) for i in range(4)]
    from domain.errors import PreviewDownloadError

    decoder = FakeDecoder(
        failures={"https://example.test/preview-1.m4a": PreviewDownloadError("404")}
    )
    repository = FakeTrackRepository(tracks)
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    result = await use_case.execute()

    assert result.processed == 3
    assert result.failed == 1
    assert repository.failures["track-1"] == 1
    # A re-run skips embedded tracks entirely and never retries the URL.
    again = await use_case.execute(max_failures=1)
    assert again.processed == 0
    assert again.failed == 0
    assert decoder.decoded_urls.count("https://example.test/preview-1.m4a") == 1


async def test_extraction_failure_marks_track_failed() -> None:
    class ExplodingExtractor(IFeatureExtractor):
        def extract(self, audio: AudioBuffer) -> AudioFeatures:
            raise ValueError("librosa exploded")

    repository = FakeTrackRepository([make_track(1), make_track(2)])
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=FakeDecoder(),
        feature_extractor=ExplodingExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    result = await use_case.execute()

    assert result.processed == 0
    assert result.failed == 2
    assert repository.failures == {"track-1": 1, "track-2": 1}


async def test_embedder_receives_bounded_batches() -> None:
    repository = FakeTrackRepository([make_track(i) for i in range(7)])
    embedder = FakeEmbedder()
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=embedder,
        cpu_executor=InlineExecutor(),
    )

    await use_case.execute(batch_size=3)

    assert embedder.batch_sizes == [3, 3, 1]


async def test_flush_failure_aborts_without_counting_tracks_as_failed() -> None:
    """Persist failures abort as infrastructure without poisoning track failure counters."""
    from domain.errors import IndexRunAbortedError

    repository = FailingUpsertRepository([make_track(i) for i in range(5)])
    embedder = FakeEmbedder()
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=embedder,
        cpu_executor=InlineExecutor(),
    )

    with pytest.raises(IndexRunAbortedError):
        await use_case.execute(batch_size=16)

    assert await repository.count_embedded() == 0
    assert repository.marked_failed == []
    assert embedder.batch_sizes == [5]
    assert repository.failures == {}


async def test_retry_failed_requeues_earlier_failures() -> None:
    """A huge max_failures must re-select tracks that exhausted their strikes."""
    repository = FakeTrackRepository([make_track(1)])
    repository.failures["track-1"] = 5  # exhausted under the default of 3
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    blocked = await use_case.execute(max_failures=3)
    retried = await use_case.execute(max_failures=10**9)

    assert blocked.processed == 0
    assert retried.processed == 1
    assert await repository.count_embedded() == 1


async def test_reindex_reprocesses_already_embedded_tracks() -> None:
    """`reindex=True` must re-decode embedded tracks (fresh embeddings)."""
    repository = FakeTrackRepository([make_track(1), make_track(2)])
    decoder = FakeDecoder()
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    first = await use_case.execute()
    again_without_reindex = await use_case.execute()
    again_with_reindex = await use_case.execute(reindex=True)

    assert first.processed == 2
    assert again_without_reindex.processed == 0  # nothing left unembedded
    assert again_with_reindex.processed == 2
    # Both previews were decoded a second time.
    assert decoder.decoded_urls.count("https://example.test/preview-1.m4a") == 2
    assert decoder.decoded_urls.count("https://example.test/preview-2.m4a") == 2


async def test_manual_track_batch_size_above_48_is_honored() -> None:
    repository = FakeTrackRepository([make_track(i) for i in range(52)])
    embedder = FakeEmbedder()
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=embedder,
        cpu_executor=InlineExecutor(),
    )

    await use_case.execute(batch_size=50)

    assert embedder.batch_sizes == [50, 2]


async def test_progress_reports_running_counters() -> None:
    repository = FakeTrackRepository([make_track(i) for i in range(5)])
    decoder = FakeDecoder(failures={"https://example.test/preview-0.m4a": OSError("x")})
    events: list[IndexProgress] = []
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    await use_case.execute(batch_size=2, progress=events.append)

    assert events, "progress callback must fire at least once"
    final = events[-1]
    assert final.processed == 4
    assert final.failed == 1
    assert all(
        earlier.processed <= later.processed and earlier.failed <= later.failed
        for earlier, later in itertools.pairwise(events)
    )


async def test_run_is_resumable_across_invocations() -> None:
    repository = FakeTrackRepository([make_track(i) for i in range(6)])
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    first = await use_case.execute(limit=4)
    second = await use_case.execute(limit=4)

    assert first.processed == 4
    assert second.processed == 2
    assert await repository.count_embedded() == 6
    # No track is embedded twice.
    assert repository.failures == {}


async def test_tracks_without_preview_url_are_skipped() -> None:
    repository = FakeTrackRepository([make_track(1), make_track(2, preview_url=None)])
    decoder = FakeDecoder()
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    result = await use_case.execute()

    assert result.processed == 1
    assert decoder.decoded_urls == ["https://example.test/preview-1.m4a"]


async def test_concurrent_decode_does_not_deadlock_with_backpressure() -> None:
    """A queue smaller than the chunk plus 16 in-flight decodes must complete."""
    repository = FakeTrackRepository([make_track(i) for i in range(40)])
    decoder = FakeDecoder(delay_seconds=0.001)
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
        queue_maxsize=4,
        chunk_size=16,
    )

    result = await use_case.execute(batch_size=8)

    assert result.processed == 40
    assert result.failed == 0


def test_invalid_constructor_arguments_are_rejected() -> None:
    repository = FakeTrackRepository()
    decoder = FakeDecoder()
    extractor = FakeExtractor()
    embedder = FakeEmbedder()
    with pytest.raises(ValueError):
        IndexCatalog(
            track_repository=repository,
            audio_decoder=decoder,
            feature_extractor=extractor,
            audio_embedder=embedder,
            cpu_workers=0,
        )
    with pytest.raises(ValueError):
        IndexCatalog(
            track_repository=repository,
            audio_decoder=decoder,
            feature_extractor=extractor,
            audio_embedder=embedder,
            queue_maxsize=0,
        )
    with pytest.raises(ValueError):
        IndexCatalog(
            track_repository=repository,
            audio_decoder=decoder,
            feature_extractor=extractor,
            audio_embedder=embedder,
            chunk_size=0,
        )


@pytest.mark.asyncio
async def test_index_specific_track_ids() -> None:
    tracks = [
        Track(
            id=f"track-{i}",
            title=f"T{i}",
            artist="A",
            source="itunes",
            preview_url=f"http://example.com/{i}.mp3",
        )
        for i in range(10)
    ]
    repository = FakeTrackRepository(tracks)
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    result = await use_case.execute(track_ids=["track-2", "track-5"])

    assert result.processed == 2
    assert result.failed == 0
    persisted = [t for batch in repository.upsert_batches for t in batch]
    assert {t.id for t in persisted} == {"track-2", "track-5"}


@pytest.mark.asyncio
async def test_targeted_track_ids_indexes_local_file_without_preview_url() -> None:
    class _SegmentFakeDecoder(FakeDecoder):
        def __init__(self) -> None:
            super().__init__()
            self.decoded_segments: list[tuple[Path, TimeRange, int, int]] = []

        async def decode_segment(
            self,
            path: Path,
            time_range: Any,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            self.decoded_segments.append((path, time_range, sample_rate, channels))
            return AudioBuffer(pcm_bytes=bytes(24), sample_rate=sample_rate)

    local_long = Track(
        id="local:long",
        title="Cut",
        artist="Local Artist",
        duration_seconds=200.0,
        preview_url=None,
        local_path="tracks/cut.flac",
        source="local",
    )
    local_tiny = Track(
        id="local:tiny",
        title="Tiny Cut",
        artist="Local Artist",
        duration_seconds=0.0002,
        preview_url=None,
        local_path="tracks/tiny.flac",
        source="local",
    )
    repository = FakeTrackRepository([local_long, local_tiny])
    decoder = _SegmentFakeDecoder()
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    result = await use_case.execute(track_ids=["local:long", "local:tiny"])

    assert result.processed == 2
    assert result.failed == 0
    assert decoder.decoded_urls == []
    assert decoder.decoded_segments == [
        (Path("tracks/cut.flac"), TimeRange(35.0, 65.0), 24_000, 1),
        (Path("tracks/cut.flac"), TimeRange(85.0, 115.0), 24_000, 1),
        (Path("tracks/cut.flac"), TimeRange(129.0, 159.0), 24_000, 1),
        (Path("tracks/tiny.flac"), TimeRange(0.0, 0.001), 24_000, 1),
    ]
    persisted = [t for batch in repository.upsert_batches for t in batch]
    assert {t.embed_source for t in persisted} == {"local_core"}


@pytest.mark.asyncio
async def test_local_file_without_duration_decodes_initial_thirty_seconds() -> None:
    class _SegmentFakeDecoder(FakeDecoder):
        def __init__(self) -> None:
            super().__init__()
            self.decoded_segments: list[tuple[Path, TimeRange, int, int]] = []

        async def decode_segment(
            self,
            path: Path,
            time_range: Any,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            self.decoded_segments.append((path, time_range, sample_rate, channels))
            return AudioBuffer(pcm_bytes=bytes(24), sample_rate=sample_rate)

    local_unknown_duration = Track(
        id="local:unknown-dur",
        title="Short Unprobed Cut",
        artist="Local Artist",
        duration_seconds=None,
        preview_url=None,
        local_path="tracks/short.flac",
        source="local",
    )
    repository = FakeTrackRepository([local_unknown_duration])
    decoder = _SegmentFakeDecoder()
    use_case = IndexCatalog(
        track_repository=repository,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    result = await use_case.execute(track_ids=["local:unknown-dur"])

    assert result.processed == 1
    assert result.failed == 0
    assert decoder.decoded_segments == [
        (Path("tracks/short.flac"), TimeRange(0.0, 90.0), 24_000, 1),
    ]
    persisted = [t for batch in repository.upsert_batches for t in batch]
    assert persisted[0].embed_source == "local_core"


async def test_index_catalog_triggers_vector_maintenance_when_processed() -> None:
    class TrackingRepo(FakeTrackRepository):
        def __init__(self, tracks: Sequence[Track] = ()) -> None:
            super().__init__(tracks)
            self.index_calls: list[bool] = []

        async def ensure_vector_index(self, *, wait: bool = False) -> bool:
            self.index_calls.append(wait)
            return True

    repo_with_work = TrackingRepo([make_track(1)])
    use_case = IndexCatalog(
        track_repository=repo_with_work,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    res = await use_case.execute()
    assert res.processed == 1
    assert repo_with_work.index_calls == [False]

    repo_empty = TrackingRepo([])
    empty_uc = IndexCatalog(
        track_repository=repo_empty,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    res_empty = await empty_uc.execute()
    assert res_empty.processed == 0
    assert repo_empty.index_calls == []


async def test_fallback_repository_cursor_pagination_and_termination() -> None:
    """Default ITrackRepository fallback handles >2 pages, exact boundary, retries, and reindex."""
    repo = FakeTrackRepository([make_track(i) for i in range(6)])
    p1, c1 = await repo.list_index_candidates_page(limit=2)
    assert [t.id for t in p1] == ["track-0", "track-1"]
    assert c1 is not None

    # Commit track-1 and mark track-0 failed once mid-scan; cursor must not skip or loop
    await repo.upsert_many([make_track(1).with_embedding(EmbeddingVector(values=(1.0, 0.0), dimension=2))])
    await repo.mark_index_failed("track-0")

    p2, c2 = await repo.list_index_candidates_page(limit=2, cursor=c1)
    assert [t.id for t in p2] == ["track-2", "track-3"]
    assert c2 is not None

    p3, c3 = await repo.list_index_candidates_page(limit=2, cursor=c2)
    assert [t.id for t in p3] == ["track-4", "track-5"]
    assert c3 is None  # exact boundary terminates cleanly with None

    # Reindex mode walks all 6 across 3 pages and terminates with None
    rp1, rc1 = await repo.list_index_candidates_page(limit=2, reindex=True)
    assert rc1 is not None
    rp2, rc2 = await repo.list_index_candidates_page(limit=2, cursor=rc1, reindex=True)
    assert rc2 is not None
    rp3, rc3 = await repo.list_index_candidates_page(limit=2, cursor=rc2, reindex=True)
    assert rc3 is None
    assert [t.id for t in [*rp1, *rp2, *rp3]] == [f"track-{i}" for i in range(6)]


async def test_cpu_stage_runs_workers_concurrently() -> None:
    """Multiple CPU workers extract features simultaneously instead of sequentially."""
    import concurrent.futures
    import threading
    import time

    class ConcurrencyTrackingExtractor(IFeatureExtractor):
        def __init__(self) -> None:
            self._lock = threading.Lock()
            self.active = 0
            self.max_active = 0

        def extract(self, audio: AudioBuffer) -> AudioFeatures:
            with self._lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                time.sleep(0.04)
                return AudioFeatures(bpm=BPM(126.0), key=CamelotKey("8A"))
            finally:
                with self._lock:
                    self.active -= 1

    repository = FakeTrackRepository([make_track(i) for i in range(8)])
    extractor = ConcurrencyTrackingExtractor()
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        use_case = IndexCatalog(
            track_repository=repository,
            audio_decoder=FakeDecoder(),
            feature_extractor=extractor,
            audio_embedder=FakeEmbedder(),
            cpu_executor=pool,
            cpu_workers=4,
        )
        res = await use_case.execute(batch_size=4)

    assert res.processed == 8
    assert extractor.max_active >= 2


async def test_slow_straggler_flushes_ready_batch_via_linger_timeout() -> None:
    """One slow track does not block already-decoded tracks behind a 32-track barrier."""
    commit_order: list[list[str]] = []

    class OrderTrackingRepo(FakeTrackRepository):
        async def upsert_muq_many(self, items: Sequence[Any]) -> int:
            commit_order.append([i.track_id for i in items])
            return await super().upsert_muq_many(items)

    class StragglerDecoder(IAudioDecoder):
        def __init__(self, release_slow: asyncio.Event) -> None:
            self.release_slow = release_slow
            self.slow_started = asyncio.Event()

        async def decode(self, source: Any, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
            return AudioBuffer(pcm_bytes=b"\x00" * 16, sample_rate=sample_rate)

        async def decode_url(self, url: str, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
            if "preview-0" in url:
                self.slow_started.set()
                await self.release_slow.wait()
            return AudioBuffer(pcm_bytes=b"\x00" * 16, sample_rate=sample_rate)

        async def decode_segment(self, path: Any, time_range: Any, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
            return AudioBuffer(pcm_bytes=b"\x00" * 16, sample_rate=sample_rate)

    release = asyncio.Event()
    decoder = StragglerDecoder(release)
    repo = OrderTrackingRepo([make_track(i) for i in range(5)])
    use_case = IndexCatalog(
        track_repository=repo,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
        decode_workers=4,
        batch_linger_seconds=0.02,
    )
    run_task = asyncio.create_task(use_case.execute(batch_size=4))
    await decoder.slow_started.wait()
    # Wait up to 0.3s for the fast batch track-1..4 to flush while track-0 is still stalled
    for _ in range(30):
        if any("track-1" in batch for batch in commit_order):
            break
        await asyncio.sleep(0.01)
    assert any("track-1" in batch for batch in commit_order)
    release.set()
    res = await run_task
    assert res.processed == 5


async def test_targeted_track_ids_uses_get_embedded_ids_without_vector_load() -> None:
    """get_many returns metadata with embedding=None; get_embedded_ids must skip embedded tracks."""

    class MetadataOnlyGetManyRepo(FakeTrackRepository):
        async def get_embedded_ids(self, track_ids: Sequence[str]) -> frozenset[str]:
            return frozenset(
                tid
                for tid in track_ids
                if tid in self._tracks and self._tracks[tid].embedding is not None
            )

        async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
            return [
                Track(
                    id=tid,
                    title=self._tracks[tid].title,
                    artist=self._tracks[tid].artist,
                    source=self._tracks[tid].source,
                    preview_url=self._tracks[tid].preview_url,
                )
                for tid in track_ids
                if tid in self._tracks
            ]

    vec = EmbeddingVector(values=(1.0, 0.0), dimension=2)
    repo = MetadataOnlyGetManyRepo(
        [
            make_track(1).with_embedding(vec),
            make_track(2),
        ]
    )
    decoder = FakeDecoder()
    use_case = IndexCatalog(
        track_repository=repo,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    res = await use_case.execute(track_ids=["track-1", "track-2"])
    assert res.processed == 1
    assert decoder.decoded_urls == ["https://example.test/preview-2.m4a"]


async def test_bottleneck_timings_report_separate_measures_and_zero_on_empty() -> None:
    """Reports committed tracks_per_minute, input_wait, embed_call, and persist separately."""
    tick = [0.0]

    def clock() -> float:
        return tick[0]

    class TimedDecoder(FakeDecoder):
        async def decode_url(self, url: str, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
            tick[0] += 0.5
            return await super().decode_url(url, sample_rate=sample_rate, channels=channels)

    class TimedEmbedder(FakeEmbedder):
        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            tick[0] += 1.0
            return super().embed_batch(audios)

    class TimedRepo(FakeTrackRepository):
        async def upsert_muq_many(self, items: Sequence[Any]) -> int:
            tick[0] += 0.25
            return await super().upsert_muq_many(items)

    empty_uc = IndexCatalog(
        track_repository=FakeTrackRepository([]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
        clock=clock,
    )
    empty_res = await empty_uc.execute()
    assert empty_res.processed == 0
    assert empty_res.input_wait_seconds == 0.0
    assert empty_res.embed_call_seconds == 0.0
    assert empty_res.persist_seconds == 0.0
    assert empty_res.tracks_per_minute == 0.0

    tick[0] = 0.0
    events: list[IndexProgress] = []
    repo = TimedRepo([make_track(i) for i in range(4)])
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=TimedDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=TimedEmbedder(),
        cpu_executor=InlineExecutor(),
        decode_workers=1,
        clock=clock,
    )
    res = await uc.execute(batch_size=4, progress=events.append)
    assert res.processed == 4
    assert res.input_wait_seconds == pytest.approx(2.0)  # 4 * 0.5s before batch
    assert res.embed_call_seconds == pytest.approx(1.0)
    assert res.persist_seconds == pytest.approx(0.25)
    assert res.elapsed_seconds == pytest.approx(3.25)
    assert res.cold_start_seconds == pytest.approx(3.25)
    assert res.tracks_per_minute == pytest.approx(4 / 3.25 * 60.0)
    assert events[-1].tracks_per_minute == pytest.approx(4 / 3.25 * 60.0)


@pytest.mark.parametrize(
    "stall_stage",
    ["full_queues", "decode", "cpu", "embed_thread", "persist"],
)
async def test_cancel_and_restart_leaves_event_loop_responsive_and_isolated(
    stall_stage: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling at any active stage settles off-loop without overlap or late writes."""
    import concurrent.futures
    import threading

    entered = asyncio.Event()
    release_sync = threading.Event()
    release_async = asyncio.Event()
    gpu_overlap_detected = False
    active_gpu = 0
    gpu_lock = threading.Lock()
    job1_late_write = False

    class InstrumentedRepo(FakeTrackRepository):
        def __init__(self, tracks: Sequence[Track]) -> None:
            super().__init__(tracks)
            self.job2_started = False

        async def upsert_muq_many(self, items: Sequence[Any]) -> int:
            nonlocal job1_late_write
            if stall_stage == "persist" and not self.job2_started and not entered.is_set():
                entered.set()
                await release_async.wait()
            if self.job2_started and any(i.track_id.startswith("job1-") for i in items):
                job1_late_write = True
            return await super().upsert_muq_many(items)

    class InstrumentedDecoder(IAudioDecoder):
        async def decode(self, source: Any, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
            return AudioBuffer(pcm_bytes=b"\x00" * 16, sample_rate=sample_rate)

        async def decode_url(self, url: str, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
            if stall_stage == "decode" and "job1" in url and not entered.is_set():
                entered.set()
                await release_async.wait()
            return AudioBuffer(pcm_bytes=b"\x00" * 16, sample_rate=sample_rate)

        async def decode_segment(self, path: Any, time_range: Any, *, sample_rate: int = 48_000, channels: int = 1) -> AudioBuffer:
            return AudioBuffer(pcm_bytes=b"\x00" * 16, sample_rate=sample_rate)

    class InstrumentedExtractor(IFeatureExtractor):
        def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
            self.loop = loop

        def extract(self, audio: AudioBuffer) -> AudioFeatures:
            if stall_stage == "cpu" and not release_sync.is_set():
                self.loop.call_soon_threadsafe(entered.set)
                release_sync.wait(timeout=1.0)
            return AudioFeatures(bpm=BPM(126.0), key=CamelotKey("8A"))

    class InstrumentedEmbedder(FakeEmbedder):
        def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
            super().__init__()
            self.loop = loop

        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            nonlocal active_gpu, gpu_overlap_detected
            with gpu_lock:
                active_gpu += 1
                if active_gpu > 1:
                    gpu_overlap_detected = True
            try:
                if stall_stage in ("full_queues", "embed_thread") and not release_sync.is_set():
                    self.loop.call_soon_threadsafe(entered.set)
                    release_sync.wait(timeout=1.0)
                return super().embed_batch(audios)
            finally:
                with gpu_lock:
                    active_gpu -= 1

    loop = asyncio.get_running_loop()
    job1_tracks = [
        Track(
            id=f"job1-{i}",
            title=f"J1 {i}",
            artist="A",
            source="itunes",
            preview_url=f"https://example.test/job1-{i}.m4a",
        )
        for i in range(6)
    ]
    repo = InstrumentedRepo(job1_tracks)
    embedder = InstrumentedEmbedder(loop)
    decoder = InstrumentedDecoder()
    extractor = InstrumentedExtractor(loop)

    import domain.use_cases.index_catalog as index_catalog_mod

    if stall_stage == "cpu":
        monkeypatch.setattr(
            index_catalog_mod,
            "ProcessPoolExecutor",
            concurrent.futures.ThreadPoolExecutor,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        uc1 = IndexCatalog(
            track_repository=repo,
            audio_decoder=decoder,
            feature_extractor=extractor,
            audio_embedder=embedder,
            cpu_executor=pool if stall_stage != "cpu" else None,
            cpu_workers=2,
            decode_workers=4,
            queue_maxsize=1,
            batch_linger_seconds=0.01,
        )

        t1 = asyncio.create_task(uc1.execute(batch_size=1))
        await asyncio.wait_for(entered.wait(), timeout=2.0)
        if stall_stage == "full_queues":
            await asyncio.sleep(0.03)  # let decode_queue and embed_queue fill behind embedder

        t1.cancel()

        # Verify event loop stays responsive during cancellation drain while releasing sync thread slightly later
        async def ping_loop() -> int:
            ticks = 0
            while not t1.done() and ticks < 20:
                await asyncio.sleep(0.005)
                ticks += 1
            return ticks

        async def release_worker() -> None:
            await asyncio.sleep(0.03)
            release_sync.set()
            release_async.set()

        ping_task = asyncio.create_task(ping_loop())
        rel_task = asyncio.create_task(release_worker())
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(t1, timeout=2.0)
        await rel_task
        loop_ticks = await ping_task
        assert loop_ticks >= 1  # event loop kept ticking during teardown

    # Immediately start Job 2 cleanly without old GPU overlap or late Job 1 DB writes
    repo.job2_started = True
    job2_track = Track(
        id="job2-0",
        title="J2 0",
        artist="B",
        source="itunes",
        preview_url="https://example.test/job2-0.m4a",
    )
    await repo.upsert_many([job2_track])
    uc2 = IndexCatalog(
        track_repository=repo,
        audio_decoder=decoder,
        feature_extractor=extractor,
        audio_embedder=embedder,
        cpu_executor=InlineExecutor(),
    )
    res2 = await uc2.execute(track_ids=["job2-0"])
    assert res2.processed == 1
    assert gpu_overlap_detected is False
    assert job1_late_write is False


async def test_targeted_33000_ids_with_limit_1_and_alias_committed_count() -> None:
    """Targeted 33k track_ids must chunk lookups and processed must match committed count."""

    class RecordingRepo(FakeTrackRepository):
        def __init__(self, tracks: Sequence[Track]) -> None:
            super().__init__(tracks)
            self.max_lookup_chunk = 0

        async def get_embedded_ids(self, track_ids: Sequence[str]) -> frozenset[str]:
            self.max_lookup_chunk = max(self.max_lookup_chunk, len(track_ids))
            assert len(track_ids) <= 500
            return await super().get_embedded_ids(track_ids)

        async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
            self.max_lookup_chunk = max(self.max_lookup_chunk, len(track_ids))
            assert len(track_ids) <= 500
            return await super().get_many(track_ids)

    repo = RecordingRepo([make_track(0), make_track(1)])
    many_ids = [f"track-{i}" for i in range(33_000)]
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    res = await uc.execute(track_ids=many_ids, limit=1)
    assert res.processed == 1
    assert 0 < repo.max_lookup_chunk <= 500

    class AliasCollapsingRepo(FakeTrackRepository):
        async def upsert_muq_many(self, items: Sequence[Any]) -> int:
            # Simulate canonical alias collapse: 2 input tracks commit as 1 canonical row.
            await super().upsert_muq_many(items[:1])
            return 1

    alias_repo = AliasCollapsingRepo([make_track(10), make_track(11)])
    uc_alias = IndexCatalog(
        track_repository=alias_repo,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    res_alias = await uc_alias.execute(batch_size=2)
    assert res_alias.processed == 1


async def test_cancel_before_queued_embed_starts_does_not_deadlock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling while an embed callable is still queued unstarted must exit promptly."""
    import threading

    import domain.use_cases.index_catalog as index_catalog_mod

    blocker_started = threading.Event()
    blocker_release = threading.Event()
    queued_event = threading.Event()
    embed_calls = 0

    class BusyEmbedPool(concurrent.futures.ThreadPoolExecutor):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._blocker = super().submit(self._hold)

        def _hold(self) -> None:
            blocker_started.set()
            blocker_release.wait(timeout=2.0)

        def submit(self, fn: Any, /, *args: Any, **kwargs: Any):  # type: ignore[override]
            queued_event.set()
            return super().submit(fn, *args, **kwargs)

    class CountingEmbedder(FakeEmbedder):
        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            nonlocal embed_calls
            embed_calls += 1
            return super().embed_batch(audios)

    monkeypatch.setattr(index_catalog_mod, "ThreadPoolExecutor", BusyEmbedPool)

    uc = IndexCatalog(
        track_repository=FakeTrackRepository([make_track(1)]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=CountingEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    task = asyncio.create_task(uc.execute(batch_size=1))
    await asyncio.to_thread(blocker_started.wait, 1.0)
    await asyncio.to_thread(queued_event.wait, 1.0)

    task.cancel()
    await asyncio.sleep(0.02)
    blocker_release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1.0)
    assert embed_calls == 0


async def test_double_cancel_while_persisting_waits_for_drain_and_keeps_loop_responsive() -> None:
    """Second cancel during teardown must NOT abandon active persistence or block the loop."""
    persist_entered = asyncio.Event()
    persist_release = asyncio.Event()
    persist_finished = asyncio.Event()

    class SlowPersistRepo(FakeTrackRepository):
        async def upsert_muq_many(self, items: Sequence[Any]) -> int:
            persist_entered.set()
            await persist_release.wait()
            try:
                return await super().upsert_muq_many(items)
            finally:
                persist_finished.set()

    uc = IndexCatalog(
        track_repository=SlowPersistRepo([make_track(1)]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    task = asyncio.create_task(uc.execute(batch_size=1))
    await asyncio.wait_for(persist_entered.wait(), timeout=1.0)

    task.cancel()
    await asyncio.sleep(0.01)
    task.cancel()  # Second cancel arrives while _settle_and_drain is waiting for persist_task.

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while not persist_finished.is_set() and ticks < 30:
            await asyncio.sleep(0.005)
            ticks += 1

    async def releaser() -> None:
        await asyncio.sleep(0.04)
        persist_release.set()

    tick_task = asyncio.create_task(ticker())
    rel_task = asyncio.create_task(releaser())
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1.5)

    assert persist_finished.is_set(), "Cancelled execute() returned before persistence settled!"
    await rel_task
    await tick_task
    assert ticks >= 1


async def test_pcm_buffers_released_before_persistence() -> None:
    """Decoded PCM buffers must have zero live strong references once persistence starts."""
    import gc
    import weakref

    class TrackableAudioBuffer(AudioBuffer):
        pass

    buffer_refs: list[weakref.ref[TrackableAudioBuffer]] = []
    saw_live_refs_in_persist: list[int] = []

    class TrackingDecoder(FakeDecoder):
        async def decode_url(
            self, url: str, *, sample_rate: int = 48_000, channels: int = 1
        ) -> AudioBuffer:
            buf = TrackableAudioBuffer(pcm_bytes=b"\x01" * 64, sample_rate=sample_rate)
            buffer_refs.append(weakref.ref(buf))
            return buf

    class TrackingPersistRepo(FakeTrackRepository):
        async def upsert_muq_many(self, items: Sequence[Any]) -> int:
            gc.collect()
            saw_live_refs_in_persist.append(
                sum(1 for ref in buffer_refs if ref() is not None)
            )
            return await super().upsert_muq_many(items)

    uc = IndexCatalog(
        track_repository=TrackingPersistRepo([make_track(1), make_track(2)]),
        audio_decoder=TrackingDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    res = await uc.execute(batch_size=2)
    assert res.processed == 2
    assert len(buffer_refs) == 2
    assert saw_live_refs_in_persist == [0]


async def test_index_catalog_backlog_gates_filter_year_and_genre_family() -> None:
    tracks = [
        replace(make_track(1), genre="Melodic Techno", release_year=2023),
        replace(make_track(2), genre="Techno", release_year=1998),
        replace(make_track(3), genre="Pop", release_year=2023),
        replace(make_track(4), genre=None, release_year=2023),
    ]
    repo = FakeTrackRepository(tracks)
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    res = await uc.execute(
        min_year=2018,
        allowed_genres=("Techno",),
        electronic_only=True,
        allow_missing_genre=False,
    )
    assert res.processed == 1
    embedded = await repo.get_embedded_ids(["track-1", "track-2", "track-3", "track-4"])
    assert embedded == {"track-1"}


def test_index_catalog_classify_checks_transient_subclass_before_preview_download() -> None:
    from domain.errors import (
        AudioDecodeError,
        FFmpegNotFoundError,
        PreviewDownloadError,
        PreviewTransientError,
    )

    assert IndexCatalog._classify(PreviewTransientError("503 exhausted")) == "infrastructure"
    assert IndexCatalog._classify(FFmpegNotFoundError("no ffmpeg")) == "infrastructure"
    assert IndexCatalog._classify(PreviewDownloadError("404")) == "track"
    assert IndexCatalog._classify(AudioDecodeError("corrupt")) == "track"


@pytest.mark.parametrize("kind", ["ffmpeg", "transient", "embed", "persist"])
async def test_index_catalog_aborts_on_infrastructure_errors_without_failing_tracks(
    kind: str,
) -> None:
    from domain.errors import (
        FFmpegNotFoundError,
        IndexRunAbortedError,
        PreviewTransientError,
    )

    class InfraDecoder(FakeDecoder):
        async def decode_url(self, url: str, **kwargs: Any) -> AudioBuffer:
            if kind == "ffmpeg":
                raise FFmpegNotFoundError("ffmpeg missing")
            if kind == "transient":
                raise PreviewTransientError("503 service unavailable")
            return await super().decode_url(url, **kwargs)

    class FailingEmbedder(FakeEmbedder):
        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            if kind == "embed":
                raise RuntimeError("CUDA out of memory")
            return super().embed_batch(audios)

    class FailingPersistRepo(FakeTrackRepository):
        async def upsert_muq_many(self, items: Sequence[Any]) -> int:
            if kind == "persist":
                raise OSError("disk full")
            return await super().upsert_muq_many(items)

    tracks = [make_track(1), make_track(2), make_track(3)]
    repo = FailingPersistRepo(tracks)

    for _run in range(3):
        uc = IndexCatalog(
            track_repository=repo,
            audio_decoder=InfraDecoder(),
            feature_extractor=FakeExtractor(),
            audio_embedder=FailingEmbedder(),
            cpu_executor=InlineExecutor(),
            decode_workers=1,
            cpu_workers=1,
        )
        with pytest.raises(IndexRunAbortedError):
            await uc.execute(batch_size=3, max_failures=3)

    assert repo.failures == {}
    remaining = await repo.list_unembedded(limit=10, max_failures=3)
    assert [t.id for t in remaining] == ["track-1", "track-2", "track-3"]


async def test_index_catalog_track_errors_increment_single_track_and_continue() -> None:
    from domain.errors import AudioDecodeError, PreviewDownloadError

    class PerTrackDecoder(FakeDecoder):
        async def decode_url(self, url: str, **kwargs: Any) -> AudioBuffer:
            if "1.m4a" in url:
                raise PreviewDownloadError("404 not found")
            if "2.m4a" in url:
                raise AudioDecodeError("bad stream")
            return await super().decode_url(url, **kwargs)

    class ValueErrExtractor(FakeExtractor):
        calls = 0

        def extract(self, audio: AudioBuffer) -> AudioFeatures:
            ValueErrExtractor.calls += 1
            if ValueErrExtractor.calls == 1:
                raise ValueError("silent track features")
            return super().extract(audio)

    repo = FakeTrackRepository([make_track(1), make_track(2), make_track(3), make_track(4)])
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=PerTrackDecoder(),
        feature_extractor=ValueErrExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
        decode_workers=1,
        cpu_workers=1,
    )
    res = await uc.execute(batch_size=4)
    assert res.processed == 1
    assert res.failed == 3
    assert repo.failures == {"track-1": 1, "track-2": 1, "track-3": 1}


async def test_index_catalog_unclassified_error_retries_once_and_aborts_on_two_tracks() -> None:
    from domain.errors import IndexRunAbortedError

    class FlakyThenBadDecoder(FakeDecoder):
        def __init__(self) -> None:
            super().__init__()
            self.attempts: dict[str, int] = {}

        async def decode_url(self, url: str, **kwargs: Any) -> AudioBuffer:
            self.attempts[url] = self.attempts.get(url, 0) + 1
            if "preview-1.m4a" in url and self.attempts[url] == 1:
                raise RuntimeError("glitched socket")
            if "preview-2.m4a" in url:
                raise RuntimeError("persistent single track weirdness")
            return await super().decode_url(url, **kwargs)

    repo1 = FakeTrackRepository([make_track(1), make_track(2), make_track(3)])
    dec1 = FlakyThenBadDecoder()
    uc1 = IndexCatalog(
        track_repository=repo1,
        audio_decoder=dec1,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
        decode_workers=1,
        cpu_workers=1,
    )
    res1 = await uc1.execute(batch_size=3)
    assert res1.processed == 2
    assert res1.failed == 1
    assert repo1.failures == {"track-2": 1}
    assert dec1.attempts["https://example.test/preview-1.m4a"] == 2
    assert dec1.attempts["https://example.test/preview-2.m4a"] == 2

    class TwoTrackOutageDecoder(FakeDecoder):
        async def decode_url(self, url: str, **kwargs: Any) -> AudioBuffer:
            raise RuntimeError("CDN outage 500")

    repo2 = FakeTrackRepository([make_track(1), make_track(2), make_track(3)])
    uc2 = IndexCatalog(
        track_repository=repo2,
        audio_decoder=TwoTrackOutageDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
        decode_workers=1,
        cpu_workers=1,
    )
    with pytest.raises(IndexRunAbortedError, match="CDN outage"):
        await uc2.execute(batch_size=3)
    assert "track-2" not in repo2.failures
    assert "track-3" not in repo2.failures


async def test_index_catalog_broken_process_pool_aborts_immediately_without_marking_track_failed() -> None:
    from concurrent.futures.process import BrokenProcessPool

    from domain.errors import IndexRunAbortedError

    class BrokenExtractor(IFeatureExtractor):
        def extract(self, audio: AudioBuffer) -> AudioFeatures:
            raise BrokenProcessPool("worker died abruptly")

    repo = FakeTrackRepository([make_track(1)])
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=FakeDecoder(),
        feature_extractor=BrokenExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    with pytest.raises(IndexRunAbortedError, match="worker died abruptly"):
        await uc.execute(batch_size=1)
    assert repo.failures == {}


async def test_index_catalog_backlog_gate_requests_full_page_size_and_targeted_liked_scopes() -> None:
    from domain.entities.track import LikedArtist
    from domain.interfaces.repositories import ILikedArtistRepository

    class FakeLikedRepo(ILikedArtistRepository):
        def __init__(self, names: Sequence[str]) -> None:
            from domain._validation import normalize_artist_key

            self._items = [
                LikedArtist(artist_name=n, normalized_key=normalize_artist_key(n))
                for n in names
            ]

        async def like(self, artist_name: str) -> LikedArtist:
            raise NotImplementedError

        async def unlike(self, artist_name: str) -> bool:
            return False

        async def is_liked(self, artist_name: str) -> bool:
            return False

        async def list_all(self) -> Sequence[LikedArtist]:
            return tuple(self._items)

        async def get_liked_keys(self) -> frozenset[str]:
            return frozenset(i.normalized_key for i in self._items)

        async def count(self) -> int:
            return len(self._items)

    class PageRecordingRepo(FakeTrackRepository):
        def __init__(self, tracks: Sequence[Track]) -> None:
            super().__init__(tracks)
            self.page_limits: list[int] = []

        async def list_index_candidates_page(
            self,
            limit: int = 100,
            *,
            cursor: str | None = None,
            max_failures: int = 3,
            reindex: bool = False,
        ) -> tuple[Sequence[Track], str | None]:
            self.page_limits.append(limit)
            return await super().list_index_candidates_page(
                limit=limit,
                cursor=cursor,
                max_failures=max_failures,
                reindex=reindex,
            )

    tracks = [
        Track(
            id="t-old",
            title="Old",
            artist="Other DJ",
            genre="Techno",
            release_year=2015,
            preview_url="https://example.test/old.m4a",
            source="itunes",
        ),
        Track(
            id="t-other",
            title="New Other",
            artist="Other DJ",
            genre="Techno",
            release_year=2024,
            preview_url="https://example.test/other.m4a",
            source="itunes",
        ),
        Track(
            id="t-sonin",
            title="Nordic",
            artist="SØNIN",
            genre="Melodic Techno",
            release_year=2024,
            preview_url="https://example.test/sonin.m4a",
            source="itunes",
        ),
    ]

    # 1. Under backlog gate (min_year=2020), page_size (32) is requested even when limit=1!
    page_repo = PageRecordingRepo(tracks)
    uc_paged = IndexCatalog(
        track_repository=page_repo,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
        chunk_size=32,
    )
    res_paged = await uc_paged.execute(limit=1, batch_size=1, min_year=2020)
    assert res_paged.processed == 1
    assert page_repo.page_limits[0] == 32

    # 2. Targeted artists=["Sonin"] matches "SØNIN" via stdlib ligature folding & enforces max_failures/backlog gate
    scope_repo = FakeTrackRepository(tracks)
    scope_repo.failures["t-other"] = 5
    dec = FakeDecoder()
    uc_artists = IndexCatalog(
        track_repository=scope_repo,
        audio_decoder=dec,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
        liked_artist_repository=FakeLikedRepo(["SØNIN"]),
    )
    res_art = await uc_artists.execute(artists=["Sonin"], batch_size=2)
    assert res_art.processed == 1
    assert dec.decoded_urls == ["https://example.test/sonin.m4a"]

    # 3. prioritize_liked orders liked artist ("SØNIN") ahead of earlier queue tracks ("t-other")!
    prio_repo = FakeTrackRepository(tracks)
    prio_dec = FakeDecoder()
    uc_prio = IndexCatalog(
        track_repository=prio_repo,
        audio_decoder=prio_dec,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
        liked_artist_repository=FakeLikedRepo(["SØNIN"]),
        decode_workers=1,
    )
    res_prio = await uc_prio.execute(
        limit=2,
        batch_size=1,
        prioritize_liked=True,
        min_year=2020,
    )
    assert res_prio.processed == 2
    assert prio_dec.decoded_urls == [
        "https://example.test/sonin.m4a",
        "https://example.test/other.m4a",
    ]


async def test_index_catalog_reraises_cancelled_error_in_finally_and_cleans_executors_on_init_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import domain.use_cases.index_catalog as index_mod

    # 1. If ProcessPoolExecutor construction raises, embed_executor is inside try: so nothing leaks
    embed_shutdowns = 0
    real_tpe = index_mod.ThreadPoolExecutor

    class SpyThreadPool(real_tpe):
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            nonlocal embed_shutdowns
            embed_shutdowns += 1
            super().shutdown(wait=wait, cancel_futures=cancel_futures)

    def boom_ppe(**kwargs: Any) -> Any:
        raise OSError("cannot spawn process pool")

    monkeypatch.setattr(index_mod, "ThreadPoolExecutor", SpyThreadPool)
    monkeypatch.setattr(index_mod, "ProcessPoolExecutor", boom_ppe)

    uc_fail = IndexCatalog(
        track_repository=FakeTrackRepository([make_track(1)]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=None,
    )
    with pytest.raises(OSError, match="cannot spawn"):
        await uc_fail.execute()
    # Either embed_executor wasn't created before ProcessPoolExecutor or was cleanly shut down in finally:
    assert embed_shutdowns in (0, 1)

    # 2. CancelledError arriving DURING finally: teardown must NOT be swallowed!
    import threading as _th

    in_shutdown = asyncio.Event()
    allow_finish = _th.Event()

    class SlowShutdownPool(real_tpe):
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            loop.call_soon_threadsafe(in_shutdown.set)
            allow_finish.wait(timeout=1.0)
            super().shutdown(wait=wait, cancel_futures=cancel_futures)

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(index_mod, "ThreadPoolExecutor", SlowShutdownPool)

    uc_cancel_finally = IndexCatalog(
        track_repository=FakeTrackRepository([make_track(1)]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    task = asyncio.create_task(uc_cancel_finally.execute())
    await asyncio.wait_for(in_shutdown.wait(), timeout=2.0)
    task.cancel()
    await asyncio.sleep(0.02)
    allow_finish.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2.0)


async def test_local_first_decode_fallback_no_fallback_on_upgrade_and_queue_caps() -> None:
    from domain.errors import AudioDecodeError

    class DualDecoder(FakeDecoder):
        def __init__(self, *, seg_errors: dict[str, Exception] | None = None) -> None:
            super().__init__()
            self.seg_errors = seg_errors or {}
            self.decoded_segments: list[tuple[Path, TimeRange]] = []

        async def decode_segment(
            self,
            path: Path,
            time_range: Any,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            self.decoded_segments.append((path, time_range))
            err = self.seg_errors.get(str(path))
            if err is not None:
                raise err
            return AudioBuffer(pcm_bytes=b"\x00" * 16, sample_rate=sample_rate)

    vec = EmbeddingVector(values=(1.0, 0.0), dimension=2)

    # (a) Both local_path and preview_url -> decodes local_path first and sets embed_source='local_core'
    both_track = Track(
        id="itunes:both",
        title="Both",
        artist="Artist",
        duration_seconds=200.0,
        preview_url="https://example.test/both.m4a",
        local_path="/m/both.flac",
        source="itunes",
    )
    repo_a = FakeTrackRepository([both_track])
    dec_a = DualDecoder()
    uc_a = IndexCatalog(
        track_repository=repo_a,
        audio_decoder=dec_a,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    res_a = await uc_a.execute(track_ids=["itunes:both"])
    assert res_a.processed == 1
    assert dec_a.decoded_urls == []
    assert len(dec_a.decoded_segments) == 3
    assert repo_a.upsert_batches[0][0].embed_source == "local_core"

    # (b) local_upgrade_only=False with corrupt/missing local_path falls back to preview_url (embed_source='preview')
    for err in (OSError("missing"), AudioDecodeError("corrupt")):
        repo_b = FakeTrackRepository([both_track])
        dec_b = DualDecoder(seg_errors={str(Path("/m/both.flac")): err})
        uc_b = IndexCatalog(
            track_repository=repo_b,
            audio_decoder=dec_b,
            feature_extractor=FakeExtractor(),
            audio_embedder=FakeEmbedder(),
            cpu_executor=InlineExecutor(),
        )
        res_b = await uc_b.execute(track_ids=["itunes:both"], local_upgrade_only=False)
        assert res_b.processed == 1
        assert dec_b.decoded_urls == ["https://example.test/both.m4a"]
        assert repo_b.upsert_batches[0][0].embed_source == "preview"

    # (c) local_upgrade_only=True with missing/corrupt local_path fails tracks WITHOUT preview fallback or abort
    bad1 = Track(
        id="itunes:bad1",
        title="Bad 1",
        artist="Artist",
        duration_seconds=200.0,
        preview_url="https://example.test/bad1.m4a",
        local_path="/m/bad1.flac",
        source="itunes",
        embedding=vec,
        embed_source="preview",
    )
    bad2 = Track(
        id="itunes:bad2",
        title="Bad 2",
        artist="Artist",
        duration_seconds=200.0,
        preview_url="https://example.test/bad2.m4a",
        local_path="/m/bad2.flac",
        source="itunes",
        embedding=vec,
        embed_source="preview",
    )
    bad3 = Track(
        id="itunes:bad3",
        title="Bad 3",
        artist="Artist",
        duration_seconds=200.0,
        preview_url="https://example.test/bad3.m4a",
        local_path="/m/bad3.flac",
        source="itunes",
        embedding=vec,
        embed_source="preview",
    )
    repo_c = FakeTrackRepository([bad1, bad2, bad3])
    dec_c = DualDecoder(
        seg_errors={
            str(Path("/m/bad1.flac")): OSError("missing file"),
            str(Path("/m/bad2.flac")): OSError("missing file"),
            str(Path("/m/bad3.flac")): AudioDecodeError("corrupt"),
        }
    )
    uc_c = IndexCatalog(
        track_repository=repo_c,
        audio_decoder=dec_c,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    res_c = await uc_c.execute(
        track_ids=["itunes:bad1", "itunes:bad2", "itunes:bad3"],
        local_upgrade_only=True,
    )
    assert res_c.processed == 0
    assert res_c.failed == 3
    assert dec_c.decoded_urls == []
    assert repo_c.failures == {"itunes:bad1": 1, "itunes:bad2": 1, "itunes:bad3": 1}

    # (d) Already-embedded preview track WITH local_path IS emitted/upgraded when local_upgrade_only=True, reindex=False;
    #     already-local_core track is skipped; queue/batch size capped to min(queue_maxsize, 16)
    upg_prev = Track(
        id="itunes:upg",
        title="Upgrade Me",
        artist="Artist",
        duration_seconds=200.0,
        preview_url="https://example.test/upg.m4a",
        local_path="/m/upg.flac",
        source="itunes",
        embedding=vec,
        embed_source="preview",
    )
    already_core = Track(
        id="local:done",
        title="Already Core",
        artist="Artist",
        duration_seconds=200.0,
        preview_url="https://example.test/done.m4a",
        local_path="/m/done.flac",
        source="local",
        embedding=vec,
        embed_source="local_core",
        muq_mulan_embedded=True,
        muq_embed_source="local_core",
    )
    many_upg = [
        Track(
            id=f"itunes:u{i}",
            title=f"U{i}",
            artist="Artist",
            duration_seconds=120.0,
            preview_url=f"https://example.test/u{i}.m4a",
            local_path=f"/m/u{i}.flac",
            source="itunes",
            embedding=vec,
            embed_source="preview",
        )
        for i in range(20)
    ]

    class SpyRepo(FakeTrackRepository):
        def __init__(self, tracks: Sequence[Track]) -> None:
            super().__init__(tracks)
            self.resolve_calls: list[dict[str, Any]] = []

        async def resolve_index_candidate_ids(self, **kwargs: Any) -> tuple[str, ...]:
            self.resolve_calls.append(dict(kwargs))
            return await super().resolve_index_candidate_ids(**kwargs)

    repo_d = SpyRepo([upg_prev, already_core, *many_upg])
    dec_d = DualDecoder()
    emb_d = FakeEmbedder()
    uc_d = IndexCatalog(
        track_repository=repo_d,
        audio_decoder=dec_d,
        feature_extractor=FakeExtractor(),
        audio_embedder=emb_d,
        cpu_executor=InlineExecutor(),
        queue_maxsize=64,
    )
    res_d = await uc_d.execute(local_upgrade_only=True, reindex=False, batch_size=32)
    assert repo_d.resolve_calls and repo_d.resolve_calls[0]["local_upgrade_only"] is True
    assert res_d.processed == 21
    assert dec_d.decoded_urls == []
    assert all(bs <= 16 for bs in emb_d.batch_sizes)
    persisted_d = {t.id: t for batch in repo_d.upsert_batches for t in batch}
    assert "local:done" not in persisted_d
    assert persisted_d["itunes:upg"].embed_source == "local_core"

    # (e) Normal preview-only run carries embed_source='preview' end-to-end
    repo_e = FakeTrackRepository([make_track(99)])
    uc_e = IndexCatalog(
        track_repository=repo_e,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    res_e = await uc_e.execute()
    assert res_e.processed == 1
    assert repo_e.upsert_batches[0][0].embed_source == "preview"


async def test_local_upgrade_self_heals_missing_downloaded_file_only() -> None:
    from domain.errors import AudioDecodeError, AudioFileMissingError

    class MissingAndCorruptDecoder(FakeDecoder):
        async def decode_segment(
            self,
            path: Path,
            time_range: Any,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            if "missing" in str(path):
                raise AudioFileMissingError(f"audio file not found: {path}")
            raise AudioDecodeError(f"corrupt media: {path}")

    class TrackingRepo(FakeTrackRepository):
        def __init__(self, tracks: Sequence[Track]) -> None:
            super().__init__(tracks)
            self.cleared_paths: list[str] = []

        async def clear_local_path(self, track_id: str) -> bool:
            self.cleared_paths.append(track_id)
            t = self._tracks.get(track_id)
            if t is not None and t.source != "local" and t.local_path is not None:
                self._tracks[track_id] = replace(t, local_path=None)
                return True
            return False

        async def resolve_index_candidate_ids(self, **kwargs: Any) -> tuple[str, ...]:
            if kwargs.get("local_upgrade_only"):
                return tuple(
                    t.id for t in self._tracks.values() if t.local_path
                )
            return await super().resolve_index_candidate_ids(**kwargs)

    dl_missing = Track(
        id="itunes:dl_missing",
        title="Gone Download",
        artist="Artist A",
        source="itunes",
        preview_url="https://example.test/gone.m4a",
        local_path="/downloads/missing.m4a",
        duration_seconds=200.0,
    )
    local_missing = Track(
        id="local:own_missing",
        title="Gone Local",
        artist="Artist B",
        source="local",
        preview_url=None,
        local_path="/music/missing.flac",
        duration_seconds=200.0,
    )
    dl_corrupt = Track(
        id="itunes:dl_corrupt",
        title="Corrupt Download",
        artist="Artist C",
        source="itunes",
        preview_url="https://example.test/corrupt.m4a",
        local_path="/downloads/corrupt.m4a",
        duration_seconds=200.0,
    )
    repo = TrackingRepo([dl_missing, local_missing, dl_corrupt])
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=MissingAndCorruptDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    res = await uc.execute(local_upgrade_only=True, reindex=False)

    assert res.processed == 0
    assert res.failed == 3
    assert repo.cleared_paths == ["itunes:dl_missing"]
    assert repo.failures.get("itunes:dl_missing", 0) == 0
    assert repo.failures["local:own_missing"] == 1
    assert repo.failures["itunes:dl_corrupt"] == 1


async def test_global_reindex_yields_local_only_tracks_in_second_pass() -> None:
    class SegFakeDecoder(FakeDecoder):
        def __init__(self) -> None:
            super().__init__()
            self.segments: list[str] = []

        async def decode_segment(
            self,
            path: Path,
            time_range: Any,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            self.segments.append(str(path))
            return AudioBuffer(pcm_bytes=bytes(24), sample_rate=sample_rate)

    class TwoPassRepo(FakeTrackRepository):
        async def resolve_local_only_index_ids(
            self, max_failures: int = 3
        ) -> Sequence[str]:
            return tuple(
                t.id
                for t in self._tracks.values()
                if not t.preview_url
                and t.local_path
                and self.failures.get(t.id, 0) < max_failures
            )

    prev_track = make_track(1)
    local_only = Track(
        id="local:only1",
        title="Local Only",
        artist="Artist L",
        source="local",
        preview_url=None,
        local_path="/m/only1.flac",
        duration_seconds=180.0,
    )
    repo = TwoPassRepo([prev_track, local_only])
    decoder = SegFakeDecoder()
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    res = await uc.execute(reindex=True, limit=0)

    assert res.processed == 2
    assert decoder.decoded_urls == ["https://example.test/preview-1.m4a"]
    assert len(decoder.segments) >= 1
    persisted = {t.id: t for batch in repo.upsert_batches for t in batch}
    assert persisted["local:only1"].embed_source == "local_core"


async def test_explicit_track_ids_enforces_blacklist_and_max_failures_unless_retry_failed() -> None:
    from domain.interfaces.repositories import IBlacklistRepository

    class FakeBlacklist(IBlacklistRepository):
        async def add(self, entry: Any) -> Any:
            return entry

        async def remove(self, entry_id: int) -> bool:
            return False

        async def list_all(
            self,
            kind: str | None = None,
            *,
            limit: int = 100,
            offset: int = 0,
        ) -> Sequence[Any]:
            return ()

        async def count(self, kind: str | None = None) -> int:
            return 2

        async def is_artist_blocked(self, normalized_artist: str) -> bool:
            return normalized_artist == "blocked artist"

        async def is_track_blocked(self, normalized_track_key: str) -> bool:
            return normalized_track_key == "artist ok|blocked title"

        async def get_blocked_artist_keys(self) -> frozenset[str]:
            return frozenset({"blocked artist"})

        async def get_blocked_track_keys(self) -> frozenset[str]:
            return frozenset({"artist ok|blocked title"})

    class FailureAwareRepo(FakeTrackRepository):
        async def get_index_failure_counts(
            self, track_ids: Sequence[str]
        ) -> dict[str, int]:
            return {tid: self.failures.get(tid, 0) for tid in track_ids if tid in self._tracks}

    t_ok = Track(
        id="t:ok",
        title="Good Title",
        artist="Artist Ok",
        source="itunes",
        preview_url="https://example.test/ok.m4a",
    )
    t_bl_artist = Track(
        id="t:bl_artist",
        title="Any",
        artist="Blocked Artist",
        source="itunes",
        preview_url="https://example.test/bla.m4a",
    )
    t_bl_track = Track(
        id="t:bl_track",
        title="Blocked Title",
        artist="Artist Ok",
        source="itunes",
        preview_url="https://example.test/blt.m4a",
    )
    t_failed = Track(
        id="t:failed",
        title="Failed Title",
        artist="Artist Ok",
        source="itunes",
        preview_url="https://example.test/fail.m4a",
    )
    repo = FailureAwareRepo([t_ok, t_bl_artist, t_bl_track, t_failed])
    repo.failures["t:failed"] = 3

    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        blacklist_repository=FakeBlacklist(),
        cpu_executor=InlineExecutor(),
    )

    res_strict = await uc.execute(
        track_ids=["t:ok", "t:bl_artist", "t:bl_track", "t:failed"],
        max_failures=3,
        retry_failed=False,
    )
    assert res_strict.processed == 1
    assert {t.id for b in repo.upsert_batches for t in b} == {"t:ok"}

    repo.upsert_batches.clear()
    res_retry = await uc.execute(
        track_ids=["t:failed", "t:bl_artist", "t:bl_track"],
        max_failures=3,
        retry_failed=True,
    )
    assert res_retry.processed == 1
    assert {t.id for b in repo.upsert_batches for t in b} == {"t:failed"}


async def test_skips_executor_creation_when_zero_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import domain.use_cases.index_catalog as ic_mod

    created: list[str] = []

    class BoomProcessPool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            created.append("process")
            raise AssertionError("ProcessPoolExecutor must not be created for 0 candidates")

    class BoomThreadPool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            created.append("thread")
            raise AssertionError("ThreadPoolExecutor must not be created for 0 candidates")

    monkeypatch.setattr(ic_mod, "ProcessPoolExecutor", BoomProcessPool)
    monkeypatch.setattr(ic_mod, "ThreadPoolExecutor", BoomThreadPool)

    repo = FakeTrackRepository([])
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=None,
    )

    res_empty = await uc.execute()
    res_explicit_empty = await uc.execute(track_ids=[])

    assert res_empty.processed == 0
    assert res_explicit_empty.processed == 0
    assert created == []


async def test_dual_embed_reuses_preview_buffer_and_uses_canonical_ids() -> None:
    from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult
    from domain.interfaces.repositories import MaestTrackEmbedding

    class RecordingStyleEmbedder(IStyleEmbedder):
        def __init__(self) -> None:
            self.received_batches: list[list[AudioBuffer]] = []

        @property
        def model_id(self) -> str:
            return "fake-maest"

        @property
        def embedding_dimension(self) -> int:
            return 3

        def embed_batch_with_styles(
            self, audios: Sequence[AudioBuffer]
        ) -> Sequence[StyleEmbeddingResult]:
            self.received_batches.append(list(audios))
            return [
                StyleEmbeddingResult(
                    vector=EmbeddingVector(values=(1.0, 0.0, 0.0), dimension=3),
                    style_tags=("Melodic House & Techno",),
                )
                for _ in audios
            ]

    class DualDecoder(FakeDecoder):
        def __init__(self) -> None:
            super().__init__()
            self.decoded_segments: list[tuple[Path, TimeRange, int, int]] = []
            self.preview_buf = AudioBuffer(pcm_bytes=b"P" * 16, sample_rate=48_000)
            self.zone_bufs = {
                TimeRange(35.0, 65.0): AudioBuffer(
                    pcm_bytes=b"0" * 16, sample_rate=48_000
                ),
                TimeRange(85.0, 115.0): AudioBuffer(
                    pcm_bytes=b"1" * 16, sample_rate=48_000
                ),
                TimeRange(129.0, 159.0): AudioBuffer(
                    pcm_bytes=b"2" * 16, sample_rate=48_000
                ),
            }

        async def decode_url(
            self, url: str, *, sample_rate: int = 48_000, channels: int = 1
        ) -> AudioBuffer:
            self.decoded_urls.append(url)
            return self.preview_buf

        async def decode_segment(
            self,
            path: Path,
            time_range: Any,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            self.decoded_segments.append((path, time_range, sample_rate, channels))
            return self.zone_bufs[time_range]

    class DualRepo(FakeTrackRepository):
        def __init__(self, tracks: Sequence[Track]) -> None:
            super().__init__(tracks)
            self.call_order: list[str] = []
            self.maest_items: list[MaestTrackEmbedding] = []

        async def upsert_many(self, tracks: Sequence[Track]) -> int:
            self.call_order.append("upsert_many")
            return await super().upsert_many(tracks)

        async def upsert_muq_many(self, items: Sequence[Any]) -> int:
            self.call_order.append("upsert_muq_many")
            for item in items:
                if item.track_id not in self._tracks:
                    self._tracks[item.track_id] = replace(
                        self._tracks["track-1"], id=item.track_id
                    )
            return await super().upsert_muq_many(items)

        async def resolve_canonical_ids(
            self, tracks: Sequence[Track]
        ) -> tuple[str, ...]:
            mapping = {"track-1": "canon-1"}
            return tuple(dict.fromkeys(mapping.get(t.id, t.id) for t in tracks))

        async def upsert_maest_many(
            self, items: Sequence[MaestTrackEmbedding]
        ) -> int:
            self.call_order.append("upsert_maest_many")
            self.maest_items.extend(items)
            return len(items)

    preview_track = make_track(1)
    local_track = Track(
        id="local:ok",
        title="Local OK",
        artist="Artist L",
        duration_seconds=200.0,
        preview_url=None,
        local_path="tracks/ok.flac",
        source="local",
    )
    repo = DualRepo([preview_track, local_track])
    decoder = DualDecoder()
    style_embedder = RecordingStyleEmbedder()
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        style_embedder=style_embedder,
        cpu_executor=InlineExecutor(),
    )

    result = await uc.execute(track_ids=["track-1", "local:ok"], batch_size=2)

    assert result.processed == 2
    assert result.failed == 0
    assert decoder.decoded_urls == ["https://example.test/preview-1.m4a"]
    # Healthy 3-zone local track reuses zone 1 directly (no 4th decode_segment call).
    assert len(decoder.decoded_segments) == 3
    assert repo.call_order == ["upsert_muq_many", "upsert_maest_many"]
    by_id = {item.track_id: item for item in repo.maest_items}
    assert set(by_id) == {"canon-1", "local:ok"}
    assert by_id["canon-1"].style_tags == ("Melodic House & Techno",)
    assert by_id["canon-1"].vector.dimension == 3
    # Preview reused in-RAM buffer and healthy local reused exact zone-1 buffer.
    received_bytes = {
        buf.pcm_bytes for batch in style_embedder.received_batches for buf in batch
    }
    assert received_bytes == {b"P" * 16, b"1" * 16}


async def test_dual_embed_local_zone0_failure_avoids_franken_clip() -> None:
    from domain.audio_sampling import plan_uniform_core_window
    from domain.errors import AudioDecodeError
    from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult
    from domain.interfaces.repositories import MaestTrackEmbedding

    class RecordingStyleEmbedder(IStyleEmbedder):
        def __init__(self) -> None:
            self.received_buffers: list[AudioBuffer] = []

        @property
        def model_id(self) -> str:
            return "fake-maest"

        @property
        def embedding_dimension(self) -> int:
            return 3

        def embed_batch_with_styles(
            self, audios: Sequence[AudioBuffer]
        ) -> Sequence[StyleEmbeddingResult]:
            self.received_buffers.extend(audios)
            return [
                StyleEmbeddingResult(
                    vector=EmbeddingVector(values=(1.0, 0.0, 0.0), dimension=3),
                    style_tags=("Techno",),
                )
                for _ in audios
            ]

    class Zone0FailingDecoder(FakeDecoder):
        def __init__(self) -> None:
            super().__init__()
            self.decoded_segments: list[tuple[Path, TimeRange, int, int]] = []

        async def decode_segment(
            self,
            path: Path,
            time_range: Any,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            self.decoded_segments.append((path, time_range, sample_rate, channels))
            if sample_rate == 16_000:
                return AudioBuffer(pcm_bytes=b"M" * 16, sample_rate=16_000)
            if time_range == TimeRange(35.0, 65.0):
                raise AudioDecodeError("corrupt intro zone 0")
            if time_range == TimeRange(85.0, 115.0):
                return AudioBuffer(pcm_bytes=b"1" * 16, sample_rate=48_000)
            return AudioBuffer(pcm_bytes=b"2" * 16, sample_rate=48_000)

    class MaestRepo(FakeTrackRepository):
        def __init__(self, tracks: Sequence[Track]) -> None:
            super().__init__(tracks)
            self.maest_items: list[MaestTrackEmbedding] = []

        async def upsert_maest_many(
            self, items: Sequence[MaestTrackEmbedding]
        ) -> int:
            self.maest_items.extend(items)
            return len(items)

    local_track = Track(
        id="local:z0fail",
        title="Corrupt Intro",
        artist="Artist L",
        duration_seconds=200.0,
        preview_url=None,
        local_path="tracks/z0fail.flac",
        source="local",
    )
    repo = MaestRepo([local_track])
    decoder = Zone0FailingDecoder()
    style_embedder = RecordingStyleEmbedder()
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=decoder,
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        style_embedder=style_embedder,
        cpu_executor=InlineExecutor(),
    )

    result = await uc.execute(track_ids=["local:z0fail"])

    assert result.processed == 1
    assert result.failed == 0
    expected_window = plan_uniform_core_window(200.0)
    assert (
        Path("tracks/z0fail.flac"),
        expected_window,
        16_000,
        1,
    ) in decoder.decoded_segments
    assert style_embedder.received_buffers == [
        AudioBuffer(pcm_bytes=b"M" * 16, sample_rate=16_000)
    ]
    assert [item.track_id for item in repo.maest_items] == ["local:z0fail"]


async def test_dual_embed_maest_failure_preserves_clap_commit() -> None:
    from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult
    from domain.interfaces.repositories import MaestTrackEmbedding

    class ExplodingStyleEmbedder(IStyleEmbedder):
        @property
        def model_id(self) -> str:
            return "fake-maest"

        @property
        def embedding_dimension(self) -> int:
            return 3

        def embed_batch_with_styles(
            self, audios: Sequence[AudioBuffer]
        ) -> Sequence[StyleEmbeddingResult]:
            raise RuntimeError("MAEST CUDA OOM")

    class TrackingMaestRepo(FakeTrackRepository):
        def __init__(self, tracks: Sequence[Track]) -> None:
            super().__init__(tracks)
            self.maest_items: list[MaestTrackEmbedding] = []

        async def upsert_maest_many(
            self, items: Sequence[MaestTrackEmbedding]
        ) -> int:
            self.maest_items.extend(items)
            for item in items:
                track = self._tracks[item.track_id]
                self._tracks[item.track_id] = replace(
                    track, maest_embedded=True, style_tags=item.style_tags
                )
            return len(items)

    repo = TrackingMaestRepo([make_track(1), make_track(2)])
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        style_embedder=ExplodingStyleEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    result = await uc.execute(batch_size=2)

    assert result.processed == 2
    assert result.failed == 0
    assert await repo.count_embedded() == 2
    assert repo.failures == {}
    assert repo.maest_items == []
    assert all(not t.maest_embedded for t in repo._tracks.values())


async def test_maest_backfill_only_skips_clap_and_cpu_and_uses_local_first_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import domain.use_cases.index_catalog as ic_mod
    from domain.audio_sampling import plan_uniform_core_window
    from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult
    from domain.interfaces.repositories import MaestTrackEmbedding

    class BoomProcessPool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("ProcessPoolExecutor must not run during MAEST backfill")

    class BoomExtractor(IFeatureExtractor):
        def extract(self, audio: AudioBuffer) -> AudioFeatures:
            raise AssertionError("Feature extractor must not run during MAEST backfill")

    class BoomClapEmbedder(FakeEmbedder):
        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            raise AssertionError("CLAP embed_batch must not run during MAEST backfill")

    class RecordingStyleEmbedder(IStyleEmbedder):
        def __init__(self) -> None:
            self.received: list[AudioBuffer] = []

        @property
        def model_id(self) -> str:
            return "fake-maest"

        @property
        def embedding_dimension(self) -> int:
            return 3

        def embed_batch_with_styles(
            self, audios: Sequence[AudioBuffer]
        ) -> Sequence[StyleEmbeddingResult]:
            self.received.extend(audios)
            return [
                StyleEmbeddingResult(
                    vector=EmbeddingVector(values=(0.0, 1.0, 0.0), dimension=3),
                    style_tags=("Deep House",),
                )
                for _ in audios
            ]

    class BackfillDecoder(FakeDecoder):
        def __init__(self) -> None:
            super().__init__()
            self.url_calls: list[tuple[str, int, int]] = []
            self.seg_calls: list[tuple[Path, TimeRange, int, int]] = []

        async def decode_url(
            self, url: str, *, sample_rate: int = 48_000, channels: int = 1
        ) -> AudioBuffer:
            self.url_calls.append((url, sample_rate, channels))
            return AudioBuffer(pcm_bytes=b"U" * 16, sample_rate=sample_rate)

        async def decode_segment(
            self,
            path: Path,
            time_range: Any,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            self.seg_calls.append((path, time_range, sample_rate, channels))
            return AudioBuffer(pcm_bytes=b"L" * 16, sample_rate=sample_rate)

    class BackfillRepo(FakeTrackRepository):
        def __init__(self, tracks: Sequence[Track]) -> None:
            super().__init__(tracks)
            self.pending_calls: list[dict[str, Any]] = []
            self.get_embedded_ids_calls = 0
            self.maest_items: list[MaestTrackEmbedding] = []

        async def get_maest_pending_ids(
            self,
            *,
            limit: int = 500,
            max_failures: int = 3,
            local_first: bool = True,
        ) -> tuple[str, ...]:
            self.pending_calls.append(
                {
                    "limit": limit,
                    "max_failures": max_failures,
                    "local_first": local_first,
                }
            )
            pending = [
                t
                for t in self._tracks.values()
                if not t.maest_embedded and self.failures.get(t.id, 0) < max_failures
            ]
            if local_first:
                pending.sort(key=lambda t: (0 if t.local_path else 1, t.id))
            return tuple(t.id for t in pending[: max(0, limit)])

        async def get_embedded_ids(self, track_ids: Sequence[str]) -> frozenset[str]:
            self.get_embedded_ids_calls += 1
            return await super().get_embedded_ids(track_ids)

        async def count_maest_embedded(self) -> int:
            return sum(1 for t in self._tracks.values() if t.maest_embedded)

        async def count_maest_pending(self, *, max_failures: int = 3) -> int:
            return sum(
                1
                for t in self._tracks.values()
                if not t.maest_embedded and self.failures.get(t.id, 0) < max_failures
            )

        async def upsert_maest_many(
            self, items: Sequence[MaestTrackEmbedding]
        ) -> int:
            self.maest_items.extend(items)
            for item in items:
                track = self._tracks[item.track_id]
                self._tracks[item.track_id] = replace(
                    track, maest_embedded=True, style_tags=item.style_tags
                )
            return len(items)

    monkeypatch.setattr(ic_mod, "ProcessPoolExecutor", BoomProcessPool)

    already_maest = replace(
        make_track(0),
        embedding=EmbeddingVector(values=(1.0, 0.0), dimension=2),
        maest_embedded=True,
    )
    clap_done_preview = replace(
        make_track(1),
        embedding=EmbeddingVector(values=(1.0, 0.0), dimension=2),
        maest_embedded=False,
    )
    pending_local = Track(
        id="local:p1",
        title="Local Pending",
        artist="Artist L",
        duration_seconds=200.0,
        preview_url=None,
        local_path="tracks/p1.flac",
        source="local",
        maest_embedded=False,
    )
    repo = BackfillRepo([already_maest, clap_done_preview, pending_local])
    decoder = BackfillDecoder()
    style_embedder = RecordingStyleEmbedder()
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=decoder,
        feature_extractor=BoomExtractor(),
        audio_embedder=BoomClapEmbedder(),
        style_embedder=style_embedder,
        cpu_executor=None,
    )

    result = await uc.execute(maest_backfill_only=True, limit=10, batch_size=2)

    assert result.processed == 2
    assert result.failed == 0
    assert result.embedded_total == 3  # count_maest_embedded(), NOT count_embedded()
    assert result.effective_cpu_workers == 0
    assert repo.pending_calls == [
        {"limit": 10, "max_failures": 3, "local_first": True}
    ]
    assert repo.get_embedded_ids_calls == 0
    assert decoder.seg_calls == [
        (Path("tracks/p1.flac"), plan_uniform_core_window(200.0), 16_000, 1)
    ]
    assert decoder.url_calls == [("https://example.test/preview-1.m4a", 16_000, 1)]
    assert {item.track_id for item in repo.maest_items} == {"local:p1", "track-1"}
    assert all(buf.sample_rate == 16_000 for buf in style_embedder.received)


async def test_maest_backfill_only_without_style_embedder_raises_value_error() -> None:
    uc = IndexCatalog(
        track_repository=FakeTrackRepository([make_track(1)]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    with pytest.raises(ValueError, match="style_embedder"):
        await uc.execute(maest_backfill_only=True)


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"artists": ("Solomun",)},
        {"liked_only": True},
        {"prioritize_liked": True},
        {"local_upgrade_only": True},
    ],
)
async def test_maest_backfill_only_rejects_incompatible_scope_flags(
    bad_kwargs: dict[str, Any],
) -> None:
    from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult

    class StubStyleEmbedder(IStyleEmbedder):
        @property
        def model_id(self) -> str:
            return "fake-maest"

        @property
        def embedding_dimension(self) -> int:
            return 3

        def embed_batch_with_styles(
            self, audios: Sequence[AudioBuffer]
        ) -> Sequence[StyleEmbeddingResult]:
            return []

    uc = IndexCatalog(
        track_repository=FakeTrackRepository([make_track(1)]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        style_embedder=StubStyleEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    with pytest.raises(ValueError, match="maest_backfill_only"):
        await uc.execute(maest_backfill_only=True, **bad_kwargs)


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"maest_backfill_only": True},
        {"artists": ("Solomun",)},
        {"liked_only": True},
        {"prioritize_liked": True},
        {"local_upgrade_only": True},
        {"reindex": True},
    ],
)
async def test_muq_backfill_only_and_maest_backfill_mutual_exclusions(
    bad_kwargs: dict[str, Any],
) -> None:
    from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult

    class StubStyleEmbedder(IStyleEmbedder):
        model_id = "fake-maest"
        embedding_dimension = 3

        def embed_batch_with_styles(
            self, audios: Sequence[AudioBuffer]
        ) -> Sequence[StyleEmbeddingResult]:
            return []

    uc = IndexCatalog(
        track_repository=FakeTrackRepository([make_track(1)]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        style_embedder=StubStyleEmbedder(),
        cpu_executor=InlineExecutor(),
    )

    with pytest.raises(ValueError, match="muq_backfill_only"):
        await uc.execute(muq_backfill_only=True, **bad_kwargs)

    with pytest.raises(ValueError, match="maest_backfill_only"):
        await uc.execute(maest_backfill_only=True, reindex=True)


async def test_muq_backfill_only_skips_cpu_retains_24k_and_allows_targeted_track_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import domain.use_cases.index_catalog as ic_mod
    from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult

    class BoomProcessPool:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise AssertionError("ProcessPoolExecutor must not run during MuQ backfill")

    class BoomExtractor(IFeatureExtractor):
        def extract(self, audio: AudioBuffer) -> AudioFeatures:
            raise AssertionError("Feature extractor must not run during MuQ backfill")

    class RecordingAcousticEmbedder(IAudioEmbedder):
        model_id = "fake-muq-large"
        embedding_dimension = 3

        def __init__(self) -> None:
            self.seen_sample_rates: list[int] = []
            self.events: list[str] = []

        def embed(self, audio: AudioBuffer) -> EmbeddingVector:
            return EmbeddingVector(values=(0.0, 0.0, 1.0), dimension=3)

        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            self.events.append("large")
            self.seen_sample_rates.extend(a.sample_rate for a in audios)
            return [EmbeddingVector(values=(0.0, 0.0, 1.0), dimension=3) for _ in audios]

        def offload_to_cpu(self) -> None:
            self.events.append("offload_large")

    class SpyStyleEmbedder(IStyleEmbedder):
        model_id = "fake-maest"
        embedding_dimension = 3

        def __init__(self, events: list[str]) -> None:
            self._events = events

        def embed_batch_with_styles(
            self, audios: Sequence[AudioBuffer]
        ) -> Sequence[StyleEmbeddingResult]:
            raise AssertionError("MAEST must not run during MuQ backfill")

        def offload_to_cpu(self) -> None:
            self._events.append("offload_maest")

    class SpyMulanEmbedder(FakeEmbedder):
        def __init__(self, events: list[str]) -> None:
            super().__init__()
            self._events = events

        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            self._events.append("mulan")
            assert all(a.sample_rate == 24_000 for a in audios)
            return super().embed_batch(audios)

        def offload_to_cpu(self) -> None:
            self._events.append("offload_mulan")

    class Recording24kDecoder(FakeDecoder):
        def __init__(self) -> None:
            super().__init__()
            self.url_rates: list[int] = []
            self.seg_rates: list[int] = []

        async def decode_url(
            self, url: str, *, sample_rate: int = 48_000, channels: int = 1
        ) -> AudioBuffer:
            self.url_rates.append(sample_rate)
            return AudioBuffer(pcm_bytes=b"P" * 24, sample_rate=sample_rate)

        async def decode_segment(
            self,
            path: Path,
            time_range: Any,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            self.seg_rates.append(sample_rate)
            return AudioBuffer(pcm_bytes=b"L" * 24, sample_rate=sample_rate)

    class MuqBackfillRepo(FakeTrackRepository):
        def __init__(self, tracks: Sequence[Track]) -> None:
            super().__init__(tracks)
            self.count_muq_pending_calls = 0

        async def count_muq_pending(
            self, max_failures: int = 3, exclude_local_path: bool = False
        ) -> int:
            self.count_muq_pending_calls += 1
            return await super().count_muq_pending(max_failures, exclude_local_path)

    monkeypatch.setattr(ic_mod, "ProcessPoolExecutor", BoomProcessPool)

    events: list[str] = []
    mulan = SpyMulanEmbedder(events)
    large = RecordingAcousticEmbedder()
    large.events = events
    style = SpyStyleEmbedder(events)
    decoder = Recording24kDecoder()

    t_done = replace(
        make_track(0),
        maest_embedded=True,
        muq_mulan_embedded=True,
        muq_large_embedded=True,
    )
    t_local = Track(
        id="local:p1",
        title="Local Pending",
        artist="Artist",
        duration_seconds=200.0,
        preview_url=None,
        local_path="tracks/p1.flac",
        source="local",
        maest_embedded=True,
    )
    t_prev = replace(make_track(1), release_year=2024, genre="Techno", maest_embedded=True)
    repo = MuqBackfillRepo([t_done, t_local, t_prev])
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=decoder,
        feature_extractor=BoomExtractor(),
        audio_embedder=mulan,
        acoustic_embedder=large,
        style_embedder=style,
        sequential_gpu_offload=True,
        cpu_executor=None,
    )

    # Backlog gate triggers full count_muq_pending() scan; limit=2 covers local_first + preview
    res = await uc.execute(
        muq_backfill_only=True, limit=2, min_year=2020, batch_size=2
    )
    assert repo.count_muq_pending_calls == 1
    assert res.processed == 2
    assert res.embedded_total == 3  # count_muq_mulan_embedded (t_done + t_local + t_prev)
    assert res.effective_cpu_workers == 0
    assert decoder.url_rates == [24_000]
    assert len(decoder.seg_rates) == 3
    assert all(r == 24_000 for r in decoder.seg_rates)
    assert all(r == 24_000 for r in large.seen_sample_rates)
    assert events[0] in ("offload_maest", "offload_large")
    assert "mulan" in events and "large" in events
    assert events.index("offload_mulan") < events.index("large")
    assert events[-3:] == ["offload_large", "offload_maest", "offload_mulan"]

    # Targeted track_ids allowed with muq_backfill_only, skipping already-complete MuQ track
    repo2 = MuqBackfillRepo([t_done, t_local])
    events.clear()
    decoder2 = Recording24kDecoder()
    uc2 = IndexCatalog(
        track_repository=repo2,
        audio_decoder=decoder2,
        feature_extractor=BoomExtractor(),
        audio_embedder=mulan,
        acoustic_embedder=large,
        style_embedder=style,
        sequential_gpu_offload=True,
        cpu_executor=None,
    )
    res2 = await uc2.execute(
        muq_backfill_only=True, track_ids=["track-0", "local:p1"], batch_size=2
    )
    assert res2.processed == 1
    assert len(decoder2.seg_rates) == 3
    assert all(r == 24_000 for r in decoder2.seg_rates)
    assert repo2.muq_batches[0][0].track_id == "local:p1"
    assert repo2.muq_batches[0][0].large_vector is not None


async def test_local_upgrade_only_checks_all_configured_models_and_offloads_in_finally() -> None:
    from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult

    events: list[str] = []

    class RecordingEmbedder(IAudioEmbedder):
        def __init__(self, tag: str, dim: int) -> None:
            self.tag = tag
            self._model_id = f"fake-{tag}"
            self._dim = dim

        @property
        def model_id(self) -> str:
            return self._model_id

        @property
        def embedding_dimension(self) -> int:
            return self._dim

        def embed(self, audio: AudioBuffer) -> EmbeddingVector:
            return EmbeddingVector(values=(1.0,) + (0.0,) * (self.embedding_dimension - 1), dimension=self.embedding_dimension)

        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            events.append(f"run_{self.tag}")
            if self.tag == "mulan" and self._boom:
                raise RuntimeError("boom")
            return [self.embed(a) for a in audios]

        def offload_to_cpu(self) -> None:
            events.append(f"offload_{self.tag}")

        _boom = False

    class RecordingStyle(IStyleEmbedder):
        model_id = "fake-maest"
        embedding_dimension = 3

        def embed_batch_with_styles(
            self, audios: Sequence[AudioBuffer]
        ) -> Sequence[StyleEmbeddingResult]:
            events.append("run_maest")
            return [
                StyleEmbeddingResult(
                    vector=EmbeddingVector(values=(1.0, 0.0, 0.0), dimension=3),
                    style_tags=("Techno",),
                )
                for _ in audios
            ]

        def offload_to_cpu(self) -> None:
            events.append("offload_maest")

    class Seg24kDecoder(FakeDecoder):
        async def decode_segment(
            self,
            path: Path,
            time_range: Any,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            assert sample_rate in (24_000, 16_000)
            return AudioBuffer(pcm_bytes=b"0" * 16, sample_rate=sample_rate)

    class UpgradeRepo(FakeTrackRepository):
        async def upsert_maest_many(self, items: Sequence[Any]) -> int:
            for item in items:
                self._tracks[item.track_id] = replace(
                    self._tracks[item.track_id], maest_embedded=True
                )
            return len(items)

    complete = Track(
        id="local:complete",
        title="Complete",
        artist="A",
        local_path="/m/complete.flac",
        duration_seconds=180.0,
        source="local",
        muq_mulan_embedded=True,
        muq_large_embedded=True,
        maest_embedded=True,
        muq_embed_source="local_core",
    )
    missing_large = Track(
        id="local:missing_large",
        title="Missing Large",
        artist="A",
        local_path="/m/ml.flac",
        duration_seconds=180.0,
        source="local",
        muq_mulan_embedded=True,
        muq_large_embedded=False,
        maest_embedded=True,
        muq_embed_source="local_core",
    )
    repo = UpgradeRepo([complete, missing_large])
    mulan = RecordingEmbedder("mulan", 2)
    large = RecordingEmbedder("large", 3)
    style = RecordingStyle()
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=Seg24kDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=mulan,
        acoustic_embedder=large,
        style_embedder=style,
        sequential_gpu_offload=True,
        cpu_executor=InlineExecutor(),
    )
    res = await uc.execute(
        track_ids=["local:complete", "local:missing_large"],
        local_upgrade_only=True,
    )
    assert res.processed == 1
    assert repo.muq_batches[0][0].track_id == "local:missing_large"
    assert events.index("offload_mulan") < events.index("run_large")
    assert events.index("offload_large") < events.index("run_maest")
    assert events[-3:] == ["offload_large", "offload_maest", "offload_mulan"]


@pytest.mark.parametrize("mode", ["muq_backfill", "no_style"])
async def test_multi_batch_sequential_offload_unloads_acoustic_before_next_batch(
    mode: str,
) -> None:
    events: list[str] = []

    class RecordingEmbedder(IAudioEmbedder):
        def __init__(self, tag: str, dim: int) -> None:
            self.tag = tag
            self._model_id = f"fake-{tag}"
            self._dim = dim

        @property
        def model_id(self) -> str:
            return self._model_id

        @property
        def embedding_dimension(self) -> int:
            return self._dim

        def embed(self, audio: AudioBuffer) -> EmbeddingVector:
            return EmbeddingVector(
                values=(1.0,) + (0.0,) * (self._dim - 1), dimension=self._dim
            )

        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            events.append(f"run_{self.tag}")
            return [self.embed(a) for a in audios]

        def offload_to_cpu(self) -> None:
            events.append(f"offload_{self.tag}")

    repo = FakeTrackRepository([make_track(1), make_track(2)])
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=RecordingEmbedder("mulan", 2),
        acoustic_embedder=RecordingEmbedder("large", 3),
        style_embedder=None,
        sequential_gpu_offload=True,
        cpu_executor=InlineExecutor(),
        decode_workers=1,
        cpu_workers=1,
    )
    res = await uc.execute(
        batch_size=1,
        muq_backfill_only=(mode == "muq_backfill"),
    )
    assert res.processed == 2
    # Must offload MuQ-large strictly BEFORE batch 2 starts MuQ-MuLan!
    first_large = events.index("run_large")
    second_mulan = events.index("run_mulan", events.index("run_mulan") + 1)
    assert "offload_large" in events[first_large:second_mulan], (
        f"Expected offload_large between batch 1 run_large and batch 2 run_mulan, got {events}"
    )


async def test_index_catalog_aborts_on_large_embedding_length_mismatch() -> None:
    from domain.errors import IndexRunAbortedError

    class ShortAcousticEmbedder(IAudioEmbedder):
        @property
        def model_id(self) -> str:
            return "short-large"

        @property
        def embedding_dimension(self) -> int:
            return 3

        def embed(self, audio: AudioBuffer) -> EmbeddingVector:
            return EmbeddingVector(values=(1.0, 0.0, 0.0), dimension=3)

        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            return []  # deliberately wrong length

    repo = FakeTrackRepository([make_track(1)])
    uc = IndexCatalog(
        track_repository=repo,
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeExtractor(),
        audio_embedder=FakeEmbedder(),
        acoustic_embedder=ShortAcousticEmbedder(),
        cpu_executor=InlineExecutor(),
    )
    with pytest.raises(IndexRunAbortedError, match="acoustic_embedder"):
        await uc.execute(batch_size=1)



