"""Unit tests for the ImportLocalLibrary use case."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from domain.entities.track import AudioBuffer, SeedArtist, Track
from domain.interfaces.audio_engine import (
    IAudioDecoder,
    IAudioEmbedder,
    IFeatureExtractor,
)
from domain.interfaces.local_library import ILocalLibraryScanner
from domain.interfaces.repositories import ISeedRepository, ITrackRepository
from domain.use_cases.import_local_library import (
    ImportLocalLibrary,
    ImportLocalProgress,
)
from domain.value_objects.audio_features import (
    BPM,
    AudioFeatures,
    CamelotKey,
    EmbeddingVector,
    TimeRange,
)


class FakeScanner(ILocalLibraryScanner):
    def __init__(self, tracks: Sequence[Track] = ()) -> None:
        self.tracks = list(tracks)
        self.scan_called_with: dict[str, Any] = {}

    async def scan(
        self,
        folder_path: Path | str,
        *,
        recursive: bool = True,
        min_duration_seconds: float = 60.0,
        max_duration_seconds: float = 900.0,
    ) -> Sequence[Track]:
        self.scan_called_with = {
            "folder_path": folder_path,
            "recursive": recursive,
            "min_duration_seconds": min_duration_seconds,
            "max_duration_seconds": max_duration_seconds,
        }
        return self.tracks


class FakeDecoder(IAudioDecoder):
    def __init__(self) -> None:
        self.decoded_ranges: list[TimeRange] = []

    async def decode(self, *args: Any, **kwargs: Any) -> AudioBuffer:
        return AudioBuffer(pcm_bytes=b"\x00" * 4800, sample_rate=48000)

    async def decode_url(self, *args: Any, **kwargs: Any) -> AudioBuffer:
        return AudioBuffer(pcm_bytes=b"\x00" * 4800, sample_rate=48000)

    async def decode_segment(
        self,
        path: Path,
        time_range: TimeRange,
        *,
        sample_rate: int = 48000,
        channels: int = 1,
    ) -> AudioBuffer:
        self.decoded_ranges.append(time_range)
        return AudioBuffer(pcm_bytes=b"\x00" * 4800, sample_rate=sample_rate)


class FakeFeatureExtractor(IFeatureExtractor):
    def extract(self, audio: AudioBuffer) -> AudioFeatures:
        return AudioFeatures(
            bpm=BPM(128.0),
            key=CamelotKey("8A"),
        )


class FakeEmbedder(IAudioEmbedder):
    model_id = "fake-clap"
    embedding_dimension = 2

    def embed(self, audio: AudioBuffer) -> EmbeddingVector:
        return EmbeddingVector(values=(0.7, 0.7), dimension=2)

    def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
        return [EmbeddingVector(values=(0.7, 0.7), dimension=2) for _ in audios]


class FakeTrackRepo(ITrackRepository):
    def __init__(self, embedded_ids: Sequence[str] = ()) -> None:
        self.saved: list[Track] = []
        self.embedded_ids = set(embedded_ids)
        self.call_order: list[str] = []
        self.muq_items: list[Any] = []
        self.maest_items: list[Any] = []
        self.fully_embedded_calls: list[dict[str, Any]] = []
        self.fully_embedded_path_calls: list[dict[str, Any]] = []

    async def upsert_many(self, tracks: Sequence[Track]) -> int:
        self.call_order.append(
            "upsert_many_meta"
            if all(t.embedding is None for t in tracks)
            else "upsert_many"
        )
        self.saved.extend(tracks)
        return len(tracks)

    async def resolve_canonical_ids(self, tracks: Sequence[Track]) -> tuple[str, ...]:
        self.call_order.append("resolve_canonical_ids")
        return tuple(dict.fromkeys(t.id for t in tracks if t.id))

    async def upsert_muq_many(self, items: Sequence[Any]) -> int:
        self.call_order.append("upsert_muq_many")
        self.muq_items.extend(items)
        by_id = {t.id: idx for idx, t in enumerate(self.saved)}
        committed = 0
        for item in items:
            idx = by_id.get(item.track_id)
            if idx is None:
                continue
            track = self.saved[idx]
            self.saved[idx] = replace(
                track,
                bpm=BPM(item.bpm) if item.bpm is not None else track.bpm,
                key=CamelotKey(item.camelot_key)
                if item.camelot_key is not None
                else track.key,
                embedding=item.mulan_vector
                if item.mulan_vector is not None
                else track.embedding,
                embed_source=item.embed_source,
                muq_embed_source=item.embed_source,
                muq_mulan_embedded=track.muq_mulan_embedded
                or item.mulan_vector is not None,
                muq_large_embedded=track.muq_large_embedded
                or item.large_vector is not None,
                is_embedded=True,
            )
            committed += 1
        return committed

    async def upsert_maest_many(self, items: Sequence[Any]) -> int:
        self.call_order.append("upsert_maest_many")
        self.maest_items.extend(items)
        by_id = {t.id: idx for idx, t in enumerate(self.saved)}
        for item in items:
            idx = by_id.get(item.track_id)
            if idx is None:
                continue
            self.saved[idx] = replace(
                self.saved[idx],
                maest_embedded=True,
                style_tags=item.style_tags,
            )
        return len(items)

    async def get_by_id(self, track_id: str) -> Track | None:
        return next((t for t in self.saved if t.id == track_id), None)

    async def get_by_external_id(self, source: str, external_id: str) -> Track | None:
        return None

    async def get_many(self, track_ids: Sequence[str]) -> Sequence[Track]:
        return [t for t in self.saved if t.id in track_ids]

    async def get_embedded_ids(self, track_ids: Sequence[str]) -> frozenset[str]:
        return frozenset(t_id for t_id in track_ids if t_id in self.embedded_ids)

    async def get_fully_embedded_ids(
        self,
        track_ids: Sequence[str],
        *,
        require_local_core: bool = False,
        require_maest: bool = True,
        require_muq_large: bool = True,
    ) -> frozenset[str]:
        self.fully_embedded_calls.append(
            {
                "track_ids": tuple(track_ids),
                "require_local_core": require_local_core,
                "require_maest": require_maest,
                "require_muq_large": require_muq_large,
            }
        )
        return await self.get_embedded_ids(track_ids)

    async def get_fully_embedded_local_paths(
        self,
        local_paths: Sequence[str],
        *,
        require_local_core: bool = False,
        require_maest: bool = True,
        require_muq_large: bool = True,
    ) -> frozenset[str]:
        self.fully_embedded_path_calls.append(
            {
                "local_paths": tuple(local_paths),
                "require_local_core": require_local_core,
                "require_maest": require_maest,
                "require_muq_large": require_muq_large,
            }
        )
        return await self.get_embedded_local_paths(local_paths)

    async def find_similar(self, *args: Any, **kwargs: Any) -> Any:
        return ()

    async def find_by_filter(self, *args: Any, **kwargs: Any) -> Any:
        return ()

    async def search_tracks(self, *args: Any, **kwargs: Any) -> Any:
        return ()

    async def mark_heard(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def set_heard(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def get_heard_ids(self) -> frozenset[str]:
        return frozenset()

    async def count(self) -> int:
        return len(self.saved)

    async def count_embedded(self) -> int:
        return len(self.saved)

    async def list_unembedded(self, *args: Any, **kwargs: Any) -> Any:
        return ()

    async def list_embedded(self, *args: Any, **kwargs: Any) -> Any:
        return ()

    async def mark_index_failed(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def list_reindexable(self, *args: Any, **kwargs: Any) -> Any:
        return ()

    async def reset_embeddings(self, engine: str = "all") -> int:
        del engine
        return 0


class FakeSeedRepo(ISeedRepository):
    def __init__(self) -> None:
        self.recorded_discoveries: list[SeedArtist] = []

    async def upsert_many(self, seeds: Sequence[SeedArtist]) -> int:
        return len(seeds)

    async def record_discovery(
        self, seeds: Sequence[SeedArtist], *, priority_increment: float = 0.05
    ) -> int:
        self.recorded_discoveries.extend(seeds)
        return len(seeds)

    async def get_by_name(self, name: str) -> SeedArtist | None:
        return None

    async def list_by_status(self, *args: Any, **kwargs: Any) -> Any:
        return ()

    async def list_by_source(
        self, source: str, limit: int = 100
    ) -> Sequence[SeedArtist]:
        return [s for s in self.recorded_discoveries if s.source == source][:limit]

    async def update_status(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def count_by_category(self, category: str) -> int:
        return len(self.recorded_discoveries)

    async def count_by_status(self, status: str) -> int:
        return len(self.recorded_discoveries)

    async def count(self) -> int:
        return len(self.recorded_discoveries)


@pytest.mark.asyncio
async def test_import_local_library_decodes_middle_window_and_persists() -> None:
    t1 = Track(
        id="local:abc1",
        title="Moon Rocks",
        artist="Enrico Sangiuliano",
        duration_seconds=360.0,
        source="local",
        local_path="/music/moon_rocks.mp3",
    )
    t2 = Track(
        id="local:abc2",
        title="Shortie",
        artist="Tale Of Us",
        duration_seconds=20.0,
        source="local",
        local_path="/music/shortie.mp3",
    )
    scanner = FakeScanner([t1, t2])
    decoder = FakeDecoder()
    features = FakeFeatureExtractor()
    embedder = FakeEmbedder()
    track_repo = FakeTrackRepo()
    seed_repo = FakeSeedRepo()

    progress_events: list[ImportLocalProgress] = []

    use_case = ImportLocalLibrary(
        scanner=scanner,
        audio_decoder=decoder,
        feature_extractor=features,
        audio_embedder=embedder,
        track_repository=track_repo,
        seed_repository=seed_repo,
        cpu_workers=1,
    )

    result = await use_case.execute(
        "/music",
        recursive=True,
        batch_size=2,
        progress=progress_events.append,
    )

    assert result.scanned == 2
    assert result.imported == 2
    assert result.embedded == 2
    assert result.failed == 0
    assert result.artists_seeded >= 2

    # Check 3-zone core audio sampling calculation
    # t1 (360s): 3 zones centered at 25% / 50% / 72% (75-105, 165-195, 244.2-274.2)
    # t2 (20s <= 90s): single clamped range (0.0, 20.0)
    assert len(decoder.decoded_ranges) == 4
    assert decoder.decoded_ranges[0] == TimeRange(75.0, 105.0)
    assert decoder.decoded_ranges[1] == TimeRange(165.0, 195.0)
    assert decoder.decoded_ranges[2] == TimeRange(244.2, 274.2)
    assert decoder.decoded_ranges[3] == TimeRange(0.0, 20.0)

    # Check persistence
    assert len(track_repo.saved) == 2
    saved_t1 = next(t for t in track_repo.saved if t.id == "local:abc1")
    assert saved_t1.bpm is not None and saved_t1.bpm.value == 128.0
    assert saved_t1.key is not None and saved_t1.key.notation == "8A"
    assert saved_t1.embedding is not None
    assert saved_t1.embed_source == "local_core"

    # Check artist seeding (priority 1.0, electronic, local-library)
    assert len(seed_repo.recorded_discoveries) == 2
    names = {s.name for s in seed_repo.recorded_discoveries}
    assert "Enrico Sangiuliano" in names
    assert "Tale Of Us" in names
    for seed in seed_repo.recorded_discoveries:
        assert seed.priority_score == 1.0
        assert seed.category == "electronic"
        assert seed.source == "local-library"

    # Check progress events
    stages = [e.stage for e in progress_events]
    assert "scanning" in stages
    assert "found" in stages
    assert "indexing" in stages
    assert "completed" in stages


@pytest.mark.asyncio
async def test_import_local_library_skips_already_embedded_unless_reindex() -> None:
    t1 = Track(
        id="local:already1",
        title="Title 1",
        artist="Artist 1",
        duration_seconds=300.0,
        source="local",
        local_path="/music/t1.mp3",
    )
    t2 = Track(
        id="local:new2",
        title="Title 2",
        artist="Artist 2",
        duration_seconds=300.0,
        source="local",
        local_path="/music/t2.mp3",
    )
    scanner = FakeScanner([t1, t2])
    decoder = FakeDecoder()
    track_repo = FakeTrackRepo(embedded_ids=["local:already1"])
    seed_repo = FakeSeedRepo()

    use_case = ImportLocalLibrary(
        scanner=scanner,
        audio_decoder=decoder,
        feature_extractor=FakeFeatureExtractor(),
        audio_embedder=FakeEmbedder(),
        track_repository=track_repo,
        seed_repository=seed_repo,
    )

    # Without reindex: only local:new2 is decoded (3 zones for 300s) and persisted
    result = await use_case.execute("/music", reindex=False)
    assert result.scanned == 2
    assert result.imported == 1
    assert len(decoder.decoded_ranges) == 3
    assert track_repo.saved[0].id == "local:new2"

    # With reindex=True: both tracks are decoded (6 zones total) and persisted
    decoder.decoded_ranges.clear()
    track_repo.saved.clear()
    result_reindex = await use_case.execute("/music", reindex=True)
    assert result_reindex.scanned == 2
    assert result_reindex.imported == 2
    assert len(decoder.decoded_ranges) == 6


@pytest.mark.asyncio
async def test_import_local_library_custom_artist_parser() -> None:
    t = Track(
        id="local:collab",
        title="Original (Ben Böhmer Remix)",
        artist="Boris Brejcha feat. Solomun",
        duration_seconds=360.0,
        source="local",
        local_path="/music/track.mp3",
    )
    scanner = FakeScanner([t])
    decoder = FakeDecoder()
    track_repo = FakeTrackRepo()
    seed_repo = FakeSeedRepo()

    # Custom collaborator parser returning multiple artists
    def mock_parser(artist: str, title: str) -> tuple[str, ...]:
        return ("Ben Böhmer", "Boris Brejcha", "Solomun")

    use_case = ImportLocalLibrary(
        scanner=scanner,
        audio_decoder=decoder,
        feature_extractor=FakeFeatureExtractor(),
        audio_embedder=FakeEmbedder(),
        track_repository=track_repo,
        seed_repository=seed_repo,
        artist_parser=mock_parser,
    )

    result = await use_case.execute("/music", seed_artists=True)
    assert result.artists_seeded == 3
    seeded = {s.name for s in seed_repo.recorded_discoveries}
    assert seeded == {"Ben Böhmer", "Boris Brejcha", "Solomun"}


@pytest.mark.asyncio
async def test_import_local_library_triggers_vector_maintenance_when_embedded() -> None:
    class TrackingTrackRepo(FakeTrackRepo):
        def __init__(self, embedded_ids: Sequence[str] = ()) -> None:
            super().__init__(embedded_ids)
            self.index_calls: list[bool] = []

        async def ensure_vector_index(self, *, wait: bool = False) -> bool:
            self.index_calls.append(wait)
            return True

    track = Track(
        id="local:new1",
        title="Title",
        artist="Artist",
        duration_seconds=180.0,
        source="local",
        local_path="/music/t1.mp3",
    )
    repo = TrackingTrackRepo()
    use_case = ImportLocalLibrary(
        scanner=FakeScanner([track]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeFeatureExtractor(),
        audio_embedder=FakeEmbedder(),
        track_repository=repo,
        seed_repository=FakeSeedRepo(),
    )
    res = await use_case.execute("/music", seed_artists=False)
    assert res.embedded == 1
    assert repo.index_calls == [False]

    repo_skip = TrackingTrackRepo(embedded_ids=["local:new1"])
    uc_skip = ImportLocalLibrary(
        scanner=FakeScanner([track]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeFeatureExtractor(),
        audio_embedder=FakeEmbedder(),
        track_repository=repo_skip,
        seed_repository=FakeSeedRepo(),
    )
    res_skip = await uc_skip.execute("/music", seed_artists=False, reindex=False)
    assert res_skip.embedded == 0
    assert repo_skip.index_calls == []


@pytest.mark.asyncio
async def test_import_local_library_skips_matched_file_embedded_at_same_path() -> None:
    class PathTrackingRepo(FakeTrackRepo):
        def __init__(self, embedded_paths: frozenset[str]) -> None:
            super().__init__()
            self._embedded_paths = embedded_paths

        async def get_embedded_local_paths(
            self, paths: Sequence[str]
        ) -> frozenset[str]:
            return frozenset(p for p in paths if p in self._embedded_paths)

    class CountingEmbedder(FakeEmbedder):
        def __init__(self) -> None:
            self.calls = 0

        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            self.calls += 1
            return super().embed_batch(audios)

    matched_track = Track(
        id="local:sha_mismatch",
        title="Fade Into You",
        artist="Solomun",
        duration_seconds=240.0,
        source="local",
        local_path="/music/fade.mp3",
    )
    repo = PathTrackingRepo(embedded_paths=frozenset({"/music/fade.mp3"}))
    embedder = CountingEmbedder()
    use_case = ImportLocalLibrary(
        scanner=FakeScanner([matched_track]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeFeatureExtractor(),
        audio_embedder=embedder,
        track_repository=repo,
        seed_repository=FakeSeedRepo(),
    )

    result = await use_case.execute("/music", seed_artists=False, reindex=False)
    assert result.scanned == 1
    assert result.embedded == 0
    assert embedder.calls == 0

    reindexed = await use_case.execute("/music", seed_artists=False, reindex=True)
    assert reindexed.scanned == 1
    assert reindexed.embedded == 1
    assert embedder.calls == 1


@pytest.mark.asyncio
async def test_import_local_library_runs_concurrently_pins_initializer_and_preserves_id3_bpm_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    import domain.use_cases.import_local_library as import_mod

    init_seen: list[Any] = []
    shutdown_waits: list[bool] = []

    class SpyPool(ThreadPoolExecutor):
        def __init__(self, *, max_workers: int = 1, initializer: Any = None, **kwargs: Any) -> None:
            init_seen.append(initializer)
            super().__init__(max_workers=max_workers)

        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
            shutdown_waits.append(wait)
            super().shutdown(wait=wait, cancel_futures=cancel_futures)

    monkeypatch.setattr(import_mod, "ProcessPoolExecutor", SpyPool)

    in_flight = 0
    max_in_flight = 0

    class ConcurrentDecoder(FakeDecoder):
        async def decode_segment(
            self,
            path: Path,
            time_range: TimeRange,
            *,
            sample_rate: int = 48000,
            channels: int = 1,
        ) -> AudioBuffer:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0.03)
            in_flight -= 1
            return AudioBuffer(pcm_bytes=b"\x00" * 4800, sample_rate=sample_rate)

    class EmptyFeatureExtractor(IFeatureExtractor):
        def extract(self, audio: AudioBuffer) -> AudioFeatures:
            return AudioFeatures(bpm=None, key=None)

    tracks = [
        Track(
            id=f"local:c{i}",
            title=f"Track {i}",
            artist="Solomun",
            duration_seconds=240.0,
            bpm=BPM(123.0),
            key=CamelotKey("9A"),
            source="local",
            local_path=f"/music/t{i}.mp3",
        )
        for i in range(4)
    ]
    repo = FakeTrackRepo()

    def worker_init() -> None:
        return None

    uc = ImportLocalLibrary(
        scanner=FakeScanner(tracks),
        audio_decoder=ConcurrentDecoder(),
        feature_extractor=EmptyFeatureExtractor(),
        audio_embedder=FakeEmbedder(),
        track_repository=repo,
        seed_repository=FakeSeedRepo(),
        cpu_workers=3,
        worker_initializer=worker_init,
    )
    res = await uc.execute("/music", batch_size=4, seed_artists=False)
    assert res.imported == 4
    assert max_in_flight >= 2
    assert init_seen == [worker_init]
    assert shutdown_waits == [True]
    for saved in repo.saved:
        assert saved.bpm == BPM(123.0)
        assert saved.key == CamelotKey("9A")


@pytest.mark.asyncio
async def test_import_local_library_three_zone_picks_loudest_for_features_and_concatenates_for_embed() -> None:
    import struct

    def _pcm_const(amplitude: float, count: int = 16) -> bytes:
        return struct.pack(f"<{count}f", *([amplitude] * count))

    zone_bufs = [
        AudioBuffer(pcm_bytes=_pcm_const(0.1), sample_rate=48000),
        AudioBuffer(pcm_bytes=_pcm_const(0.8), sample_rate=48000),
        AudioBuffer(pcm_bytes=_pcm_const(0.4), sample_rate=48000),
    ]

    class ZoneDecoder(FakeDecoder):
        async def decode_segment(
            self,
            path: Path,
            time_range: TimeRange,
            *,
            sample_rate: int = 48000,
            channels: int = 1,
        ) -> AudioBuffer:
            idx = len(self.decoded_ranges)
            self.decoded_ranges.append(time_range)
            return zone_bufs[idx]

    class SpyExtractor(IFeatureExtractor):
        def __init__(self) -> None:
            self.seen: list[AudioBuffer] = []

        def extract(self, audio: AudioBuffer) -> AudioFeatures:
            self.seen.append(audio)
            return AudioFeatures(bpm=BPM(130.0), key=CamelotKey("7A"))

    class SpyEmbedder(FakeEmbedder):
        def __init__(self) -> None:
            self.seen_batches: list[list[AudioBuffer]] = []

        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            self.seen_batches.append(list(audios))
            return super().embed_batch(audios)

    track = Track(
        id="local:core360",
        title="Peak Energy",
        artist="DJ Core",
        duration_seconds=360.0,
        source="local",
        local_path="/music/peak.flac",
    )
    decoder = ZoneDecoder()
    extractor = SpyExtractor()
    embedder = SpyEmbedder()
    repo = FakeTrackRepo()

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        uc = ImportLocalLibrary(
            scanner=FakeScanner([track]),
            audio_decoder=decoder,
            feature_extractor=extractor,
            audio_embedder=embedder,
            track_repository=repo,
            seed_repository=FakeSeedRepo(),
            cpu_executor=pool,
            cpu_workers=1,
        )
        res = await uc.execute("/music", seed_artists=False)

    assert res.embedded == 1
    assert len(decoder.decoded_ranges) == 3
    assert extractor.seen == [zone_bufs[1]]
    expected_concat = b"".join(z.pcm_bytes for z in zone_bufs)
    assert len(embedder.seen_batches) == 1
    assert embedder.seen_batches[0][0].pcm_bytes == expected_concat
    assert repo.saved[0].embed_source == "local_core"


@pytest.mark.asyncio
async def test_import_local_library_filters_blacklisted_and_skips_seeding_on_noop_reimport() -> None:
    from domain.entities.track import BlacklistEntry
    from domain.interfaces.repositories import IBlacklistRepository

    class FakeBlacklist(IBlacklistRepository):
        async def add(self, entry: BlacklistEntry) -> BlacklistEntry: return entry
        async def remove(self, entry_id: int) -> bool: return False
        async def list_all(self, **kwargs): return ()
        async def count(self, **kwargs) -> int: return 2
        async def get_blocked_artist_keys(self) -> frozenset[str]: return frozenset({"spam dj"})
        async def get_blocked_track_keys(self) -> frozenset[str]: return frozenset({"good dj|bad cut"})
        async def is_artist_blocked(self, normalized_artist: str) -> bool: return False
        async def is_track_blocked(self, normalized_track_key: str) -> bool: return False

    t_blocked_artist = Track(
        id="local:ba",
        title="Noise",
        artist="Spam DJ",
        duration_seconds=180.0,
        source="local",
        local_path="/music/ba.mp3",
    )
    t_blocked_track = Track(
        id="local:bt",
        title="Bad Cut",
        artist="Good DJ",
        duration_seconds=180.0,
        source="local",
        local_path="/music/bt.mp3",
    )
    t_ok = Track(
        id="local:ok",
        title="Good Cut",
        artist="Good DJ",
        duration_seconds=180.0,
        source="local",
        local_path="/music/ok.mp3",
    )
    decoder = FakeDecoder()
    repo = FakeTrackRepo()
    seed_repo = FakeSeedRepo()
    uc = ImportLocalLibrary(
        scanner=FakeScanner([t_blocked_artist, t_blocked_track, t_ok]),
        audio_decoder=decoder,
        feature_extractor=FakeFeatureExtractor(),
        audio_embedder=FakeEmbedder(),
        track_repository=repo,
        seed_repository=seed_repo,
        blacklist_repository=FakeBlacklist(),
    )
    res = await uc.execute("/music", seed_artists=True)
    assert res.scanned == 3
    assert res.imported == 1
    assert [t.id for t in repo.saved] == ["local:ok"]
    assert [s.name for s in seed_repo.recorded_discoveries] == ["Good DJ"]
    assert len(decoder.decoded_ranges) == 3

    # No-op re-import of already-embedded tracks must NOT seed artists again
    repo_noop = FakeTrackRepo(embedded_ids=["local:ok"])
    seed_noop = FakeSeedRepo()
    uc_noop = ImportLocalLibrary(
        scanner=FakeScanner([t_ok]),
        audio_decoder=FakeDecoder(),
        feature_extractor=FakeFeatureExtractor(),
        audio_embedder=FakeEmbedder(),
        track_repository=repo_noop,
        seed_repository=seed_noop,
    )
    res_noop = await uc_noop.execute("/music", reindex=False, seed_artists=True)
    assert res_noop.imported == 0
    assert res_noop.artists_seeded == 0
    assert seed_noop.recorded_discoveries == []


@pytest.mark.asyncio
async def test_import_local_library_3model_persistence_24k_skip_flags_and_offload() -> None:
    from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult

    events: list[str] = []
    decode_rates: list[int] = []

    class RecordingDecoder(FakeDecoder):
        async def decode_segment(
            self,
            path: Path,
            time_range: TimeRange,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            decode_rates.append(sample_rate)
            return AudioBuffer(pcm_bytes=b"\x00" * 48, sample_rate=sample_rate)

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
                values=(1.0,) + (0.0,) * (self.embedding_dimension - 1),
                dimension=self.embedding_dimension,
            )

        def embed_batch(self, audios: Sequence[AudioBuffer]) -> Sequence[EmbeddingVector]:
            events.append(f"run_{self.tag}")
            assert all(a.sample_rate == 24_000 for a in audios)
            return [self.embed(a) for a in audios]

        def offload_to_cpu(self) -> None:
            events.append(f"offload_{self.tag}")

    class RecordingStyleEmbedder(IStyleEmbedder):
        model_id = "fake-maest"
        embedding_dimension = 3

        def embed_batch_with_styles(
            self, audios: Sequence[AudioBuffer]
        ) -> Sequence[StyleEmbeddingResult]:
            events.append("run_maest")
            return [
                StyleEmbeddingResult(
                    vector=EmbeddingVector(values=(1.0, 0.0, 0.0), dimension=3),
                    style_tags=("Melodic Techno",),
                )
                for _ in audios
            ]

        def offload_to_cpu(self) -> None:
            events.append("offload_maest")

    new_track = Track(
        id="local:brand_new",
        title="Brand New",
        artist="Artist New",
        duration_seconds=300.0,
        source="local",
        local_path="/music/brand_new.flac",
    )
    repo = FakeTrackRepo()
    use_case = ImportLocalLibrary(
        scanner=FakeScanner([new_track]),
        audio_decoder=RecordingDecoder(),
        feature_extractor=FakeFeatureExtractor(),
        audio_embedder=RecordingEmbedder("mulan", 2),
        acoustic_embedder=RecordingEmbedder("large", 3),
        style_embedder=RecordingStyleEmbedder(),
        sequential_gpu_offload=True,
        track_repository=repo,
        seed_repository=FakeSeedRepo(),
        cpu_workers=1,
    )

    res = await use_case.execute("/music", seed_artists=False)

    assert res.imported == 1
    assert res.embedded == 1
    assert decode_rates == [24_000, 24_000, 24_000]
    assert repo.fully_embedded_calls == [
        {
            "track_ids": ("local:brand_new",),
            "require_local_core": True,
            "require_maest": True,
            "require_muq_large": True,
        }
    ]
    assert repo.fully_embedded_path_calls == [
        {
            "local_paths": ("/music/brand_new.flac",),
            "require_local_core": True,
            "require_maest": True,
            "require_muq_large": True,
        }
    ]
    assert repo.call_order == [
        "upsert_many_meta",
        "resolve_canonical_ids",
        "upsert_muq_many",
        "upsert_maest_many",
    ]
    assert len(repo.muq_items) == 1
    assert repo.muq_items[0].embed_source == "local_core"
    assert repo.muq_items[0].large_vector is not None
    assert len(repo.maest_items) == 1
    assert repo.saved[0].muq_mulan_embedded is True
    assert repo.saved[0].muq_large_embedded is True
    assert repo.saved[0].maest_embedded is True
    assert repo.saved[0].muq_embed_source == "local_core"
    assert events.index("offload_mulan") < events.index("run_large")
    assert events.index("offload_large") < events.index("run_maest")
    assert events[-3:] == ["offload_large", "offload_maest", "offload_mulan"]


@pytest.mark.parametrize("case", ["no_style", "empty_selected_maest"])
@pytest.mark.asyncio
async def test_import_local_library_multi_batch_offloads_acoustic_without_maest(
    case: str,
) -> None:
    from domain.errors import AudioDecodeError
    from domain.interfaces.audio_engine import IStyleEmbedder, StyleEmbeddingResult

    events: list[str] = []

    class RecordingDecoder(FakeDecoder):
        async def decode_segment(
            self,
            path: Path,
            time_range: TimeRange,
            *,
            sample_rate: int = 48_000,
            channels: int = 1,
        ) -> AudioBuffer:
            if case == "empty_selected_maest" and sample_rate == 16_000:
                raise AudioDecodeError("no dedicated maest clip")
            return AudioBuffer(pcm_bytes=b"\x00" * 48, sample_rate=sample_rate)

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

    class StubStyleEmbedder(IStyleEmbedder):
        model_id = "fake-maest"
        embedding_dimension = 3

        def embed_batch_with_styles(
            self, audios: Sequence[AudioBuffer]
        ) -> Sequence[StyleEmbeddingResult]:
            events.append("run_maest")
            return []

        def offload_to_cpu(self) -> None:
            events.append("offload_maest")

    # Short 60s tracks -> non-3-zone -> triggers dedicated 16 kHz MAEST decode
    tracks = [
        Track(
            id=f"local:mb{i}",
            title=f"Multi {i}",
            artist="Artist",
            duration_seconds=60.0,
            source="local",
            local_path=f"/music/mb{i}.flac",
        )
        for i in (1, 2)
    ]
    repo = FakeTrackRepo()
    use_case = ImportLocalLibrary(
        scanner=FakeScanner(tracks),
        audio_decoder=RecordingDecoder(),
        feature_extractor=FakeFeatureExtractor(),
        audio_embedder=RecordingEmbedder("mulan", 2),
        acoustic_embedder=RecordingEmbedder("large", 3),
        style_embedder=StubStyleEmbedder() if case == "empty_selected_maest" else None,
        sequential_gpu_offload=True,
        track_repository=repo,
        seed_repository=FakeSeedRepo(),
        cpu_workers=1,
    )

    res = await use_case.execute("/music", batch_size=1, seed_artists=False)

    assert res.imported == 2
    first_large = events.index("run_large")
    second_mulan = events.index("run_mulan", events.index("run_mulan") + 1)
    assert "offload_large" in events[first_large:second_mulan], (
        f"Expected offload_large between batch 1 run_large and batch 2 run_mulan, got {events}"
    )

