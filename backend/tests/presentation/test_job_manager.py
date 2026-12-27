"""JobManager tests: validation, turbo scoping, progress, cancel, cookies."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from api_fakes import FakeIndexCatalog, make_container

from presentation.api.job_manager import (
    JobBadRequestError,
    JobConflictError,
    JobManager,
    JobParamError,
)


class FakeRequest:
    async def is_disconnected(self) -> bool:
        return False


def parse_frame(frame: str) -> dict | None:
    if not frame.startswith("data: "):
        return None
    return json.loads(frame[len("data: ") :])


def make_manager(container, **kwargs) -> JobManager:
    return JobManager(lambda: container, **kwargs)


async def test_index_job_streams_progress_and_finishes() -> None:
    container = make_container()
    manager = make_manager(container)
    stream = manager.stream(FakeRequest())

    first = parse_frame(await stream.__anext__())
    assert first == {"type": "state", "job": None}

    await manager.start("index", {"limit": 2})
    events = []
    async for frame in stream:
        event = parse_frame(frame)
        if event is not None:
            events.append(event)

    assert [event["type"] for event in events][-1] == "done"
    progress = [event for event in events if event["type"] == "progress"]
    assert [event["job"]["processed"] for event in progress] == [1, 2]
    assert progress[-1]["job"]["failed"] == 1
    assert progress[-1]["speed"] is not None
    assert progress[-1]["memory"]["vram_total_mb"] == 6144

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "done"
    assert snapshot["result"]["processed"] == 2
    assert snapshot["result"]["failed"] == 1
    assert snapshot["result"]["embedded_total"] == 9
    assert "tracks_per_minute" in snapshot["result"]
    assert "input_wait_seconds" in snapshot["result"]
    assert "embed_call_seconds" in snapshot["result"]
    assert "persist_seconds" in snapshot["result"]
    assert progress[-1]["tracks_per_minute"] is not None
    assert manager.active is False


async def test_seed_crawl_job_streams_progress_and_finishes() -> None:
    container = make_container()
    manager = make_manager(container)
    stream = manager.stream(FakeRequest())
    await stream.__anext__()  # initial state

    await manager.start("seed-crawl", {"electronic_limit": 50, "general_limit": 10})
    events = []
    async for frame in stream:
        event = parse_frame(frame)
        if event is not None:
            events.append(event)

    assert [event["type"] for event in events][-1] == "done"
    progress = [event for event in events if event["type"] == "progress"]
    assert len(progress) == 2
    assert progress[0]["job"]["stage"] == "crawling Deezer"
    assert progress[0]["job"]["message"] == "Solomun"
    assert progress[0]["job"]["total"] == 60
    assert progress[0]["job"]["processed"] == 1
    assert progress[1]["job"]["stage"] == "writing"
    assert progress[1]["job"]["total"] == 60
    assert progress[1]["job"]["processed"] == 15

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "done"
    assert snapshot["result"] == {
        "discovered": 10,
        "llm_generated": 5,
        "written": 15,
        "electronic_total": 100,
        "general_total": 40,
        "new_pending": 0,
        "already_known": 0,
    }
    assert manager.active is False


async def test_only_one_job_at_a_time_and_cancel() -> None:
    catalog = FakeIndexCatalog()
    container = make_container(index_catalog=catalog)
    manager = make_manager(container)

    await manager.start("index", {"limit": 1})
    with pytest.raises(JobConflictError):
        await manager.start("index", {"limit": 1})

    assert await manager.cancel() is True
    await manager.wait()

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "cancelled"
    assert manager.active is False
    assert await manager.cancel() is False


async def test_invalid_parameters_are_rejected_before_starting() -> None:
    manager = make_manager(make_container())

    with pytest.raises(JobParamError):
        await manager.start("index", {"batch_size": 0})
    with pytest.raises(JobParamError):
        await manager.start("index", {"batch_size": "bogus"})
    with pytest.raises(JobParamError):
        await manager.start("index", {"cpu_workers": 0})
    with pytest.raises(JobParamError):
        await manager.start("seed-llm", {"genre": "   "})
    with pytest.raises(JobParamError):
        await manager.start("seed-itunes", {"tracks_per_term": 500})
    with pytest.raises(JobParamError):
        await manager.start("seed-itunes", {"terms": []})
    with pytest.raises(JobParamError):
        await manager.start("seed-itunes", {"terms": "   "})
    with pytest.raises(JobParamError):
        await manager.start("nope", {})


async def test_turbo_overrides_shared_instances_then_restores_them() -> None:
    container = make_container()
    FakeIndexCatalog.instances.clear()
    manager = make_manager(container, index_factory=FakeIndexCatalog)

    await manager.start("index", {"limit": 5, "turbo": True})
    await manager.wait()

    assert FakeIndexCatalog.instances[0]["cpu_workers"] == 8
    assert FakeIndexCatalog.instances[0]["decode_workers"] == 24
    assert FakeIndexCatalog.instances[0]["queue_maxsize"] == 128
    assert callable(FakeIndexCatalog.instances[0].get("worker_initializer"))
    assert callable(FakeIndexCatalog.instances[0].get("clock"))
    assert container.muq_mulan_embedder.batch_size == 8, "batch size is restored"
    assert container.audio_decoder.concurrency == 16, "concurrency is restored"

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "done"

    # Explicit overrides win over turbo preset (parity with CLI)
    FakeIndexCatalog.instances.clear()
    await manager.start(
        "index",
        {"limit": 5, "turbo": True, "cpu_workers": 10, "download_concurrency": 20},
    )
    await manager.wait()
    assert FakeIndexCatalog.instances[0]["cpu_workers"] == 10
    assert FakeIndexCatalog.instances[0]["decode_workers"] == 20


async def test_non_turbo_uses_the_shared_index_catalog() -> None:
    catalog = FakeIndexCatalog()
    container = make_container(index_catalog=catalog)
    FakeIndexCatalog.instances.clear()
    manager = make_manager(container, index_factory=FakeIndexCatalog)

    await manager.start("index", {"limit": 5, "track_batch_size": 8})
    await manager.wait()

    assert FakeIndexCatalog.instances == [], "no fresh catalog for a normal run"
    assert container.muq_mulan_embedder.batch_size == 8
    assert container.audio_decoder.concurrency == 16


async def test_index_honors_custom_cpu_workers_large_batch_and_blocks_overlap_during_cancel() -> None:
    """Custom overrides >= 48/6 are honored, and second job cannot start until cancel finishes."""
    import threading


    container = make_container()
    FakeIndexCatalog.instances.clear()
    manager = make_manager(container, index_factory=FakeIndexCatalog)

    await manager.start(
        "index",
        {
            "limit": 5,
            "batch_size": 72,
            "track_batch_size": 24,
            "cpu_workers": 8,
            "download_concurrency": 20,
        },
    )
    await manager.wait()
    assert FakeIndexCatalog.instances[-1]["cpu_workers"] == 8
    assert FakeIndexCatalog.instances[-1]["decode_workers"] == 20
    assert container.muq_mulan_embedder.batch_size == 8
    assert container.audio_decoder.concurrency == 16

    # Now verify slow shutdown during cancel keeps event loop responsive and rejects start()
    entered = asyncio.Event()
    release_sync = threading.Event()

    class SlowCancelCatalog:
        def __init__(self) -> None:
            self.stopped = False
            self.calls = 0

        async def execute(self, **_kwargs):  # type: ignore[no-untyped-def]
            from types import SimpleNamespace

            self.calls += 1
            if self.calls >= 2:
                return SimpleNamespace(processed=1, failed=0, embedded_total=1)
            try:
                entered.set()
                await asyncio.Event().wait()
            finally:
                await asyncio.to_thread(release_sync.wait, 2.0)
                self.stopped = True

    slow = SlowCancelCatalog()
    cancel_manager = make_manager(make_container(index_catalog=slow))
    await cancel_manager.start("index", {"limit": 5})
    await asyncio.wait_for(entered.wait(), timeout=1.0)

    cancel_task = asyncio.create_task(cancel_manager.cancel())
    await asyncio.sleep(0.02)
    # While Job 1 is still draining in cancel(), starting Job 2 must raise JobConflictError
    with pytest.raises(JobConflictError):
        await cancel_manager.start("index", {"limit": 1})

    # Event loop stays responsive while draining off-loop
    pong = await asyncio.wait_for(asyncio.sleep(0.01, result="ok"), timeout=0.5)
    assert pong == "ok"
    assert slow.stopped is False

    release_sync.set()
    assert await asyncio.wait_for(cancel_task, timeout=1.0) is True
    assert slow.stopped is True
    # Now Job 2 starts cleanly
    await cancel_manager.start("index", {"limit": 1})
    await cancel_manager.wait()


async def test_analyze_set_rejects_non_null_cookies_and_accepts_null_or_blank() -> None:
    container = make_container()
    manager = make_manager(container)

    with pytest.raises(JobParamError, match="cookies_file"):
        await manager.start(
            "analyze-set",
            {
                "source": "https://youtube.test/watch?v=1",
                "cookies_file": "C:/secrets/cookies.txt",
            },
        )
    with pytest.raises(JobParamError, match="cookies_from_browser"):
        await manager.start(
            "analyze-set",
            {
                "source": "https://youtube.test/watch?v=1",
                "cookies_from_browser": "firefox",
            },
        )

    await manager.start(
        "analyze-set",
        {
            "source": "https://youtube.test/watch?v=1",
            "cookies_file": None,
            "cookies_from_browser": "",
        },
    )
    await manager.wait()

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "done"
    assert snapshot["result"]["set"]["id"] == "set:1"


async def test_analyze_set_progress_emits_speed_and_failed() -> None:
    container = make_container()
    manager = make_manager(container)
    stream = manager.stream(FakeRequest())
    await stream.__anext__()  # initial state

    await manager.start(
        "analyze-set",
        {"source": "https://youtube.test/watch?v=1"},
    )
    events = []
    async for frame in stream:
        event = parse_frame(frame)
        if event is not None:
            events.append(event)

    assert [event["type"] for event in events][-1] == "done"
    progress = [event for event in events if event["type"] == "progress"]
    assert progress
    p = progress[0]
    assert "speed" in p
    assert p["job"]["stage"] == "analyze"
    assert p["job"]["processed"] == 1
    assert p["job"]["total"] == 2
    assert p["job"]["failed"] == 0


async def test_analyze_set_resets_circuit_breaker_on_start() -> None:
    class FakeShazamWithBreaker:
        def __init__(self) -> None:
            self.reset_called = False

        def reset_circuit_breaker(self) -> None:
            self.reset_called = True

    shazam = FakeShazamWithBreaker()
    container = make_container()
    container.shazam_fingerprinter = shazam
    manager = make_manager(container)

    await manager.start(
        "analyze-set",
        {"source": "https://youtube.test/watch?v=1"},
    )
    await manager.wait()
    assert shazam.reset_called is True


async def test_seed_llm_job_reports_seed_counts() -> None:
    container = make_container()
    manager = make_manager(container)

    await manager.start(
        "seed-llm", {"genre": "Melodic Techno, Afro House", "count": 100}
    )
    await manager.wait()

    call = container.build_seed_list.calls[0]
    assert call["llm_genres"] == ("Melodic Techno", "Afro House")
    assert call["llm_count"] == 100
    assert call["use_deezer"] is False

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["result"] == {
        "discovered": 10,
        "llm_generated": 5,
        "written": 15,
        "electronic_total": 100,
        "general_total": 40,
        "new_pending": 0,
        "already_known": 0,
    }


async def test_job_failure_is_captured_as_an_error_event() -> None:
    class ExplodingCatalog(FakeIndexCatalog):
        async def execute(self, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("CUDA out of memory")

    container = make_container(index_catalog=ExplodingCatalog())
    manager = make_manager(container)
    stream = manager.stream(FakeRequest())
    await stream.__anext__()  # initial state

    await manager.start("index", {"limit": 1})
    events = [parse_frame(frame) async for frame in stream]
    events = [event for event in events if event is not None]

    assert events[-1]["type"] == "error"
    assert events[-1]["message"] == "CUDA out of memory"
    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "error"
    assert snapshot["error"] == "CUDA out of memory"


async def test_missing_container_is_reported_not_crashed() -> None:
    manager = JobManager(lambda: None)
    await manager.start("index", {})
    await manager.wait()

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "error"
    assert "not ready" in (snapshot["error"] or "")


async def test_wait_is_safe_when_no_job_ran() -> None:
    manager = make_manager(make_container())
    await asyncio.wait_for(manager.wait(), timeout=1)
    assert manager.snapshot() is None


async def test_seed_itunes_job_streams_progress_and_finishes() -> None:
    container = make_container()
    manager = make_manager(container)
    stream = manager.stream(FakeRequest())
    await stream.__anext__()  # initial state

    await manager.start(
        "seed-itunes",
        {"terms": ["hypnotic techno", "Drumcode"], "tracks_per_term": 50},
    )
    events = []
    async for frame in stream:
        event = parse_frame(frame)
        if event is not None:
            events.append(event)

    assert [event["type"] for event in events][-1] == "done"
    progress = [event for event in events if event["type"] == "progress"]
    assert len(progress) == 2
    assert progress[0]["job"]["stage"] == "crawling iTunes keywords"
    assert progress[0]["job"]["total"] == 2
    assert progress[0]["job"]["processed"] == 0
    assert "hypnotic techno" in progress[0]["job"]["message"]
    assert progress[1]["job"]["processed"] == 1
    assert "Drumcode" in progress[1]["job"]["message"]

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "done"
    assert snapshot["result"] == {
        "terms_processed": 2,
        "terms_failed": 0,
        "tracks_found": 20,
        "tracks_saved": 16,
        "tracks_staged": 0,
        "artists_discovered": 8,
        "rate_limited": False,
    }


async def test_import_local_job_streams_progress_and_finishes() -> None:
    container = make_container()
    manager = make_manager(container)
    stream = manager.stream(FakeRequest())
    await stream.__anext__()  # initial state

    await manager.start(
        "import-local",
        {
            "folder_path": "C:\\Music\\Techno",
            "recursive": True,
            "seed_artists": True,
            "batch_size": 16,
            "reindex": False,
        },
    )
    events = []
    async for frame in stream:
        event = parse_frame(frame)
        if event is not None:
            events.append(event)

    assert [event["type"] for event in events][-1] == "done"
    progress = [event for event in events if event["type"] == "progress"]
    assert progress
    p = progress[0]
    assert p["job"]["stage"] == "indexing"
    assert p["job"]["processed"] == 8
    assert p["job"]["total"] == 10
    assert "speed" in p

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "done"
    assert snapshot["result"] == {
        "scanned": 10,
        "imported": 8,
        "embedded": 8,
        "failed": 0,
        "artists_seeded": 5,
    }


async def test_seed_crawl_with_local_seeds() -> None:
    container = make_container()
    manager = make_manager(container)

    await manager.start(
        "seed-crawl",
        {
            "electronic_limit": 500,
            "general_limit": 100,
            "max_depth": 1,
            "use_local_seeds": True,
        },
    )
    await manager.wait()

    assert len(container.build_seed_list.calls) == 1
    call = container.build_seed_list.calls[0]
    assert call["use_local_seeds"] is True
    assert call["electronic_limit"] == 500
    assert call["general_limit"] == 100


async def test_fetch_artist_job_validates_and_executes() -> None:
    container = make_container()
    manager = make_manager(container)

    with pytest.raises(JobParamError, match="artist must be a non-empty string"):
        await manager.start("fetch-artist", {"artist": "  "})

    await manager.start(
        "fetch-artist",
        {
            "artist": "Enrico Sangiuliano",
            "tracks_per_artist": 40,
            "auto_index": True,
            "discover_related": True,
            "related_limit": 5,
        },
    )
    await manager.wait()

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "done"
    assert snapshot["result"] == {
        "artists_processed": 1,
        "artists_failed": 0,
        "tracks_found": 10,
        "tracks_saved": 8,
        "tracks_staged": 0,
        "tracks_indexed": 8,
        "related_seeds_found": 5,
    }
    assert len(container.fetch_artist_tracks.calls) == 1
    call = container.fetch_artist_tracks.calls[0]
    assert call["artist_name"] == "Enrico Sangiuliano"
    assert call["tracks_limit"] == 40
    assert call["auto_index"] is True
    assert call["discover_related"] is True
    assert call["related_limit"] == 5


async def test_download_tracks_job_validation() -> None:
    container = make_container()
    manager = make_manager(container)

    with pytest.raises(JobParamError, match="track_ids must be a non-empty list"):
        await manager.start("download-tracks", {"track_ids": []})

    with pytest.raises(JobParamError, match="track_ids must contain non-empty strings"):
        await manager.start("download-tracks", {"track_ids": [""]})


async def test_download_tracks_job_streams_progress_and_finishes() -> None:
    container = make_container()
    manager = make_manager(container)
    stream = manager.stream(FakeRequest())
    await stream.__anext__()  # initial state

    await manager.start(
        "download-tracks",
        {
            "track_ids": ["itunes:1", "itunes:2"],
            "skip_existing": True,
        },
    )
    events = []
    async for frame in stream:
        event = parse_frame(frame)
        if event is not None:
            events.append(event)

    assert [event["type"] for event in events][-1] == "done"
    progress = [event for event in events if event["type"] == "progress"]
    assert len(progress) >= 2
    assert progress[-1]["job"]["processed"] == 2
    assert progress[-2]["job"]["stage"] == "downloading"
    assert progress[-1]["job"]["stage"] == "re-indexing local audio"

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "done"
    assert snapshot["result"] == {
        "outcome": "success",
        "total": 2,
        "downloaded": 2,
        "skipped": 0,
        "failed": 0,
        "errors": [],
        "timings": {},
        "reindexed": 2,
        "reindex_failed": 1,
    }


async def test_download_tracks_streams_starting_track_and_coarse_stages(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from domain.interfaces.downloader import TrackDownloadResult
    from domain.use_cases.download_tracks import DownloadTracks

    class StageFakeDownloader:
        async def download_track(self, track, output_dir, *, on_stage=None):
            if on_stage is not None:
                on_stage("launching_browser")
                on_stage("waiting_on_provider")
                on_stage("remuxing")
                on_stage("verifying")
            return TrackDownloadResult(
                track_id=track.id,
                file_path=f"{output_dir}/{track.id}.m4a",
                timings=(("amdl_download_s", 0.5),),
            )

    container = make_container()
    container.download_tracks = DownloadTracks(
        track_repository=container.track_repository,
        downloader=StageFakeDownloader(),
        output_dir="storage/downloads",
    )
    manager = make_manager(container)
    stream = manager.stream(FakeRequest())
    await stream.__anext__()  # initial state

    with caplog.at_level(logging.INFO):
        await manager.start(
            "download-tracks",
            {"track_ids": ["itunes:1", "itunes:1", "itunes:2"], "skip_existing": True},
        )
        events = []
        async for frame in stream:
            event = parse_frame(frame)
            if event is not None:
                events.append(event)

    progress_events = [e for e in events if e["type"] == "progress"]
    # Initial starting message must not be blank
    assert all(e["job"]["message"] != "" for e in progress_events)
    assert progress_events[0]["job"]["total"] == 2
    stages = [e["job"]["stage"] for e in progress_events]
    assert "starting" in stages
    assert "waiting_on_provider" in stages
    assert "saving" in stages
    assert any("waiting_on_provider" in rec.message for rec in caplog.records)


async def test_download_tracks_partial_and_total_failure_semantics(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from domain.interfaces.downloader import TrackDownloadResult
    from domain.use_cases.download_tracks import DownloadTracks

    class PartialFailDownloader:
        def __init__(self, fail_ids: set[str]) -> None:
            self.fail_ids = fail_ids

        async def download_track(self, track, output_dir, *, on_stage=None):
            if track.id in self.fail_ids:
                raise RuntimeError(f"Provider timeout on {track.id}")
            return TrackDownloadResult(
                track_id=track.id,
                file_path=f"{output_dir}/{track.id}.m4a",
            )

    # 1. Partial failure (downloaded=1, failed=1) -> done + outcome="partial"
    c1 = make_container()
    c1.download_tracks = DownloadTracks(
        track_repository=c1.track_repository,
        downloader=PartialFailDownloader({"itunes:2"}),
        output_dir="storage/downloads",
    )
    m1 = make_manager(c1)
    s1 = m1.stream(FakeRequest())
    await s1.__anext__()
    with caplog.at_level(logging.WARNING):
        await m1.start("download-tracks", {"track_ids": ["itunes:1", "itunes:2"]})
        async for _ in s1:
            pass
    snap1 = m1.snapshot()
    assert snap1 is not None
    assert snap1["status"] == "done"
    assert snap1["result"]["outcome"] == "partial"
    assert snap1["result"]["downloaded"] == 1
    assert snap1["result"]["failed"] == 1
    assert len(snap1["result"]["errors"]) == 1
    assert any("Provider timeout on itunes:2" in rec.message for rec in caplog.records)

    # 2. Total failure (downloaded=0, failed=2) -> status="error" with result preserved
    c2 = make_container()
    c2.download_tracks = DownloadTracks(
        track_repository=c2.track_repository,
        downloader=PartialFailDownloader({"itunes:1", "itunes:2"}),
        output_dir="storage/downloads",
    )
    m2 = make_manager(c2)
    s2 = m2.stream(FakeRequest())
    await s2.__anext__()
    await m2.start("download-tracks", {"track_ids": ["itunes:1", "itunes:2"]})
    events2 = []
    async for frame in s2:
        ev = parse_frame(frame)
        if ev is not None:
            events2.append(ev)
    assert events2[-1]["type"] == "error"
    snap2 = m2.snapshot()
    assert snap2 is not None
    assert snap2["status"] == "error"
    assert snap2["error"]
    assert snap2["result"]["outcome"] == "failed"
    assert snap2["result"]["failed"] == 2
    assert len(snap2["result"]["errors"]) == 2

    # 3. Zero downloaded + skipped=1 + failed=1 -> also outcome="failed" (status="error")
    c3 = make_container()
    t1 = c3.track_repository.tracks["itunes:1"]
    c3.track_repository.tracks["itunes:1"] = t1.with_local_path("storage/downloads/existing.m4a")
    c3.download_tracks = DownloadTracks(
        track_repository=c3.track_repository,
        downloader=PartialFailDownloader({"itunes:2"}),
        output_dir="storage/downloads",
    )
    m3 = make_manager(c3)
    s3 = m3.stream(FakeRequest())
    await s3.__anext__()
    await m3.start(
        "download-tracks",
        {"track_ids": ["itunes:1", "itunes:2"], "skip_existing": True},
    )
    async for _ in s3:
        pass
    snap3 = m3.snapshot()
    assert snap3 is not None
    assert snap3["status"] == "error"
    assert snap3["result"]["outcome"] == "failed"
    assert snap3["result"]["skipped"] == 1
    assert snap3["result"]["failed"] == 1


async def test_double_cancel_during_persistence_drain_blocks_restart_until_settled() -> None:
    """Overlapping cancel() calls during drain emit one final frame and block restart until done."""
    persist_entered = asyncio.Event()
    persist_release = asyncio.Event()
    persist_finished = asyncio.Event()
    late_writes: list[str] = []
    job1_finished = False

    class DrainingCatalog(FakeIndexCatalog):
        async def execute(self, **kwargs):  # type: ignore[no-untyped-def]
            if not job1_finished:
                try:
                    await asyncio.sleep(0)
                    persist_entered.set()
                    await persist_release.wait()
                    late_writes.append("job1-settled")
                finally:
                    # Simulate a bounded persistence drain inside finally on cancel.
                    await asyncio.sleep(0.03)
                    persist_finished.set()
            return await super().execute(**kwargs)

    container = make_container(index_catalog=DrainingCatalog())
    manager = make_manager(container)
    stream = manager.stream(FakeRequest())
    await stream.__anext__()  # initial state

    await manager.start("index", {"limit": 1})
    await asyncio.wait_for(persist_entered.wait(), timeout=1.0)

    c1 = asyncio.create_task(manager.cancel())
    await asyncio.sleep(0.005)
    c2 = asyncio.create_task(manager.cancel())
    await asyncio.sleep(0.005)

    # While persistence/teardown is still draining, job must still be active & block restart.
    assert manager.active is True
    with pytest.raises(JobConflictError, match="already running"):
        await manager.start("index", {"limit": 1})

    # Event loop/snapshot remains responsive during drain.
    snap = manager.snapshot()
    assert snap is not None and snap["status"] == "running"

    persist_release.set()
    r1, r2 = await asyncio.gather(c1, c2)
    assert (r1, r2) == (True, True)
    assert persist_finished.is_set()

    events = [parse_frame(frame) async for frame in stream]
    final_events = [e for e in events if e is not None and e.get("type") == "cancelled"]
    assert len(final_events) == 1

    # Now Job 2 restarts cleanly without interference from Job 1.
    job1_finished = True
    await manager.start("index", {"limit": 1})
    await manager.wait()
    snap2 = manager.snapshot()
    assert snap2 is not None and snap2["status"] == "done"


async def test_pipeline_turbo_payload_from_frontend_applies_turbo_and_explicit_edits() -> None:
    """Round-trip frontend buildJobParams output through JobManager for Turbo & deliberate edits."""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node not found in PATH")

    repo_root = Path(__file__).resolve().parents[3]
    module_url = (repo_root / "frontend" / "src" / "views" / "pipelineParams.ts").as_uri()
    js_script = (
        f"import {{ JOBS, buildJobParams, defaultValuesForSpec }} from '{module_url}';"
        "const spec = JOBS.find((j) => j.kind === 'index');"
        "const turboDefault = buildJobParams(spec, { ...defaultValuesForSpec(spec), turbo: true }, new Set(['turbo']));"
        "const turboEdited = buildJobParams(spec, { ...defaultValuesForSpec(spec), turbo: true, cpu_workers: '10', track_batch_size: '40', batch_size: '64' }, new Set(['turbo', 'cpu_workers', 'track_batch_size', 'batch_size']));"
        "console.log(JSON.stringify({ turboDefault, turboEdited }));"
    )
    proc = await asyncio.to_thread(
        subprocess.run,
        [node_bin, "--input-type=module", "-e", js_script],
        capture_output=True,
        text=True,
        check=True,
    )
    payloads = json.loads(proc.stdout)

    recorded_factories: list[dict] = []
    recorded_execs: list[dict] = []

    class RecordingCatalog(FakeIndexCatalog):
        def __init__(self, **kwargs) -> None:
            super().__init__()
            recorded_factories.append(kwargs)

        async def execute(self, **kwargs):  # type: ignore[no-untyped-def]
            recorded_execs.append(kwargs)
            return await super().execute(**kwargs)

    container = make_container()
    manager = make_manager(container, index_factory=RecordingCatalog)

    await manager.start("index", payloads["turboDefault"])
    await manager.wait()
    assert recorded_factories[-1]["cpu_workers"] == 8
    assert recorded_factories[-1]["decode_workers"] == 24
    assert recorded_execs[-1]["batch_size"] == 32
    assert container.muq_mulan_embedder.batch_size == 8

    await manager.start("index", payloads["turboEdited"])
    await manager.wait()
    assert recorded_factories[-1]["cpu_workers"] == 10
    assert recorded_factories[-1]["decode_workers"] == 24
    assert recorded_execs[-1]["batch_size"] == 40
    assert container.muq_mulan_embedder.batch_size == 8  # restored on exit!


async def test_cancel_does_not_clobber_job_b_started_right_as_job_a_ends() -> None:
    """Starting Job B right when Job A's task finishes must keep B running with zero cancelled event."""
    release_b = asyncio.Event()
    b_started = asyncio.Event()

    class BlockingBCatalog(FakeIndexCatalog):
        async def execute(self, **kwargs):  # type: ignore[no-untyped-def]
            b_started.set()
            await release_b.wait()
            return await super().execute(**kwargs)

    container = make_container(index_catalog=BlockingBCatalog())
    manager = make_manager(container)
    stream = manager.stream(FakeRequest())
    await stream.__anext__()  # initial state

    # Start Job A, hook done callback BEFORE cancel() runs so Job B starts
    # immediately as A finishes and before cancel()'s waiter resumes.
    await manager.start("index", {"limit": 1})
    task_a = manager._task
    assert task_a is not None
    b_launch_task: asyncio.Task | None = None

    def on_a_done(_t) -> None:
        nonlocal b_launch_task
        b_launch_task = asyncio.create_task(manager.start("index", {"limit": 2}))

    task_a.add_done_callback(on_a_done)

    # Cancel immediately before A steps into _run, so A ends with job_a.status == "running".
    cancel_result = await manager.cancel()
    assert cancel_result is True
    assert b_launch_task is not None
    await b_launch_task
    await asyncio.wait_for(b_started.wait(), timeout=1.0)

    # B must still be active and running (NOT clobbered to cancelled by A's cancel()).
    assert manager.active is True
    snap_b = manager.snapshot()
    assert snap_b is not None
    assert snap_b["status"] == "running"
    assert snap_b["params"]["limit"] == 2

    # Stream must NOT have terminated B with a premature "cancelled" event for B.
    release_b.set()
    events = [parse_frame(frame) async for frame in stream]
    cancelled_events = [e for e in events if e is not None and e.get("type") == "cancelled"]
    assert all(e["job"]["params"]["limit"] != 2 for e in cancelled_events)
    await manager.wait()
    snap_b_done = manager.snapshot()
    assert snap_b_done is not None and snap_b_done["status"] == "done"


async def test_job_manager_muq_batch_coercion_backfill_guards_gpu_lock_and_colab_handles() -> None:
    from unittest.mock import AsyncMock, MagicMock

    container = make_container()
    container.sequential_gpu_offload = True
    gpu_lock = asyncio.Lock()
    container.gpu_lock = gpu_lock

    recorded_factories: list[dict] = []
    recorded_execs: list[dict] = []
    lock_states: list[bool] = []

    class _LockSpyCatalog(FakeIndexCatalog):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            recorded_factories.append(kwargs)

        async def execute(self, **kwargs):  # type: ignore[no-untyped-def]
            recorded_execs.append(kwargs)
            lock_states.append(gpu_lock.locked())
            return await super().execute(**kwargs)

    manager = make_manager(container, index_factory=_LockSpyCatalog)

    # "" and "auto"/"AUTO" coerce to None (zero validation errors!)
    for raw_bs in ("", "auto", "AUTO"):
        await manager.start("index", {"limit": 2, "batch_size": raw_bs})
        await manager.wait()
        snap = manager.snapshot()
        assert snap is not None and snap["status"] == "done"
        assert snap["params"]["batch_size"] is None

    # muq_backfill_only allows track_ids, rejects reindex=True and maest_backfill_only
    with pytest.raises(JobBadRequestError):
        await manager.start("index", {"muq_backfill_only": True, "reindex": True})
    with pytest.raises(JobBadRequestError):
        await manager.start("index", {"maest_backfill_only": True, "reindex": True})
    with pytest.raises(JobBadRequestError):
        await manager.start(
            "index", {"muq_backfill_only": True, "maest_backfill_only": True}
        )

    await manager.start(
        "index",
        {"limit": 2, "turbo": True, "muq_backfill_only": True, "track_ids": ["itunes:1"]},
    )
    await manager.wait()
    assert recorded_factories[-1]["acoustic_embedder"] is container.muq_large_embedder
    assert recorded_factories[-1]["style_embedder"] is container.maest_embedder
    assert recorded_factories[-1]["sequential_gpu_offload"] is True
    assert recorded_execs[-1]["muq_backfill_only"] is True
    assert recorded_execs[-1]["track_ids"] == ("itunes:1",)
    assert lock_states[-1] is True

    # _run_import_colab connects all 3 LanceDB handles
    mulan_v = MagicMock()
    mulan_v.connect = AsyncMock()
    large_v = MagicMock()
    large_v.connect = AsyncMock()
    maest_v = MagicMock()
    maest_v.connect = AsyncMock()
    container.muq_mulan_vectors = mulan_v
    container.muq_large_vectors = large_v
    container.maest_vectors = maest_v

    async def _fake_import_bundle(*_a: object, **_kw: object) -> object:
        return SimpleNamespace(
            imported=1,
            failed=0,
            skipped_time_limit=0,
            skipped_locally=0,
            duplicates_skipped=0,
            export_total=1,
            export_remaining=0,
            remaining=0,
            total_tracks=1,
            total_embedded=1,
            batches_processed=1,
            results_bytes=10,
            upload_bytes=10,
            total_transfer_bytes=20,
            transfer_mb_per_1k_imported=1.0,
        )

    container.pilot_import_results_bundle = _fake_import_bundle
    await manager.start_pilot_import(results_bytes=b"{}")
    await manager.wait()
    mulan_v.connect.assert_awaited_once()
    large_v.connect.assert_awaited_once()
    maest_v.connect.assert_awaited_once()


async def test_index_abort_marks_job_error_and_records_reason() -> None:
    from domain.errors import IndexRunAbortedError

    class AbortingIndexCatalog(FakeIndexCatalog):
        async def execute(self, **kwargs):  # type: ignore[no-untyped-def]
            raise IndexRunAbortedError("FFmpeg binary missing on host")

    container = make_container(index_catalog=AbortingIndexCatalog())
    manager = make_manager(container)
    await manager.start("index", {"limit": 10})
    await manager.wait()
    snap = manager.snapshot()
    assert snap is not None
    assert snap["status"] == "error"
    assert snap["stage"] == "aborted"
    assert snap["error"] == "FFmpeg binary missing on host"


async def test_fetch_metadata_rate_limited_surfaces_in_job_result() -> None:
    from types import SimpleNamespace

    from domain.use_cases.fetch_catalog_metadata import FetchMetadataResult

    class RateLimitedFetcher:
        async def execute(self, **kwargs):  # type: ignore[no-untyped-def]
            return FetchMetadataResult(
                artists_processed=2,
                artists_failed=0,
                artists_skipped=3,
                tracks_found=40,
                tracks_saved=35,
                tracks_staged=0,
                rate_limited=True,
            )

    container = make_container()
    container.fetch_catalog_metadata = SimpleNamespace(
        execute=RateLimitedFetcher().execute
    )
    manager = make_manager(container)
    await manager.start("fetch-metadata", {"artists_limit": 5})
    await manager.wait()
    snap = manager.snapshot()
    assert snap is not None
    assert snap["status"] == "done"
    assert snap["stage"] == "rate-limited"
    assert snap["result"]["rate_limited"] is True
    assert snap["result"]["artists_failed"] == 0


async def test_seed_crawl_uses_settings_max_depth_when_omitted() -> None:
    from types import SimpleNamespace

    container = make_container()
    container.settings = SimpleNamespace(seed_crawl_max_depth=4)
    manager = make_manager(container)
    await manager.start("seed-crawl", {"electronic_limit": 20, "general_limit": 5})
    await manager.wait()

    snap = manager.snapshot()
    assert snap is not None and snap["status"] == "done"
    assert container.build_seed_list.calls[-1]["max_depth"] == 4


async def test_emit_final_delivers_terminal_event_when_sse_queue_is_full() -> None:
    container = make_container()
    manager = make_manager(container)
    small_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=2)
    manager._subscribers.add(small_queue)

    # Saturate queue with non-critical progress frames
    manager._emit({"type": "progress", "n": 1})
    manager._emit({"type": "progress", "n": 2})
    assert small_queue.full()

    await manager.start("seed-crawl", {"electronic_limit": 1, "general_limit": 0})
    await manager.wait()

    drained: list[dict[str, Any]] = []
    while not small_queue.empty():
        drained.append(small_queue.get_nowait())
    assert any(ev.get("type") == "done" for ev in drained)


async def test_index_job_total_respects_genre_and_year_gates() -> None:
    from dataclasses import replace

    from api_fakes import make_track

    tracks = [
        replace(make_track("ok_1", title="OK", artist="A", embedding=None), genre="Melodic Techno", release_year=2022, preview_url="https://ex/1.m4a"),
        replace(make_track("old_1", title="Old", artist="B", embedding=None), genre="Techno", release_year=1998, preview_url="https://ex/2.m4a"),
        replace(make_track("pop_1", title="Pop", artist="C", embedding=None), genre="Pop", release_year=2023, preview_url="https://ex/3.m4a"),
        replace(make_track("emb_1", title="Emb", artist="D", embedding=(1.0, 0.0)), genre="Techno", release_year=2023, preview_url="https://ex/4.m4a"),
    ]
    container = make_container(tracks=tracks)
    manager = make_manager(container)
    await manager.start(
        "index",
        {
            "limit": 50,
            "min_year": 2015,
            "electronic_only": True,
            "allowed_genres": ["Techno"],
            "allow_missing_genre": False,
        },
    )
    await manager.wait()
    snap = manager.snapshot()
    assert snap is not None
    assert snap["total"] == 1


def test_index_job_defaults_electronic_only_to_false() -> None:
    validated = JobManager._validate_index({})
    assert validated["electronic_only"] is False


async def test_job_schemas_bounds_comma_safe_lists_ssrf_unc_selective_scope_and_sse() -> None:
    from dataclasses import replace
    from tempfile import SpooledTemporaryFile
    from types import SimpleNamespace

    from api_fakes import make_track
    from fastapi.sse import ServerSentEvent

    import presentation.api.job_manager as jm_mod
    from presentation.api.job_schemas import validate_job_params

    # 1. Discriminated union bounds & comma-preserving list[str] | str validators
    with pytest.raises(JobParamError):
        validate_job_params("index", {"cpu_workers": 65})

    idx_list = validate_job_params(
        "index",
        {
            "artists": ["Earth, Wind & Fire", "Solomun"],
            "liked_only": True,
            "prioritize_liked": True,
        },
    )
    assert idx_list["artists"] == ["Earth, Wind & Fire", "Solomun"]
    assert idx_list["liked_only"] is True
    assert idx_list["prioritize_liked"] is True

    idx_str = validate_job_params("index", {"artists": "Solomun, ARTBAT"})
    assert idx_str["artists"] == ["Solomun", "ARTBAT"]

    fm_list = validate_job_params(
        "fetch-metadata",
        {"seed_names": ["Crosstown, Rebels", "ARTBAT"], "auto_index": True},
    )
    assert fm_list["seed_names"] == ["Crosstown, Rebels", "ARTBAT"]
    assert fm_list["auto_index"] is True

    si_cfg = validate_job_params(
        "seed-itunes", {"strict_review_broad_electronic": False}
    )
    assert si_cfg["strict_review_broad_electronic"] is False

    # 2. UNC & SSRF rejection + FakeContainer.dns_resolver
    container = make_container()
    assert callable(getattr(container, "dns_resolver", None))
    manager = make_manager(container)

    for unc in (r"\\evil-host\share\music", "//evil-host/share/music"):
        with pytest.raises(JobParamError):
            await manager.start("import-local", {"folder_path": unc})
        with pytest.raises(JobParamError):
            await manager.start("analyze-set", {"source": unc})

    for ssrf_url in (
        "http://127.0.0.1:8080/mix.mp3",
        "https://169.254.169.254/latest/meta-data/",
        "file:///etc/passwd",
        "https://localhost/set.mp3",
    ):
        with pytest.raises(JobParamError):
            await manager.start("analyze-set", {"source": ssrf_url})

    async def _private_dns(_host: str) -> tuple[str, ...]:
        return ("10.0.0.5",)

    container.dns_resolver = _private_dns
    with pytest.raises(JobParamError, match=r"private|non-public|blocked"):
        await manager.start("analyze-set", {"source": "https://rebind.test/set"})

    async def _public_dns(_host: str) -> tuple[str, ...]:
        return ("93.184.216.34",)

    container.dns_resolver = _public_dns

    # 3. Single-line operational job.error message
    class MultiLineFailCatalog(FakeIndexCatalog):
        async def execute(self, **kwargs: Any) -> Any:
            raise RuntimeError("First line error\nSecond line detail\r\nThird line")

    err_mgr = make_manager(make_container(index_catalog=MultiLineFailCatalog()))
    await err_mgr.start("index", {"limit": 1})
    await err_mgr.wait()
    err_snap = err_mgr.snapshot()
    assert err_snap is not None
    assert "\n" not in (err_snap["error"] or "")
    assert "\r" not in (err_snap["error"] or "")
    assert "First line error" in (err_snap["error"] or "")

    # 4. Selective index & fetch-metadata forwarding + liked_artist_repository in factory_kwargs
    recorded_factories: list[dict[str, Any]] = []
    recorded_execs: list[dict[str, Any]] = []

    class RecordingIndex(FakeIndexCatalog):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            recorded_factories.append(kwargs)

        async def execute(self, **kwargs: Any) -> Any:
            recorded_execs.append(kwargs)
            return await super().execute(**kwargs)

    tracks = [
        replace(
            make_track("t_ewf", artist="Earth, Wind & Fire", embedding=None),
            preview_url="https://ex/1.m4a",
        ),
        replace(
            make_track("t_other", artist="Other DJ", embedding=None),
            preview_url="https://ex/2.m4a",
        ),
    ]
    sel_container = make_container(tracks=tracks)
    await sel_container.liked_artist_repository.like("Earth, Wind & Fire")
    sel_mgr = make_manager(sel_container, index_factory=RecordingIndex)
    await sel_mgr.start(
        "index",
        {
            "limit": 50,
            "turbo": True,
            "artists": ["Earth, Wind & Fire"],
            "liked_only": True,
            "prioritize_liked": True,
        },
    )
    await sel_mgr.wait()
    assert (
        recorded_factories[-1].get("liked_artist_repository")
        is sel_container.liked_artist_repository
    )
    assert recorded_execs[-1]["artists"] == ("Earth, Wind & Fire",)
    assert recorded_execs[-1]["liked_only"] is True
    assert recorded_execs[-1]["prioritize_liked"] is True
    assert sel_mgr.snapshot()["total"] == 1

    fm_calls: list[dict[str, Any]] = []

    class RecordingFetchMeta:
        async def execute(self, **kwargs: Any) -> Any:
            fm_calls.append(kwargs)
            return SimpleNamespace(
                artists_processed=1,
                artists_failed=0,
                artists_skipped=0,
                tracks_found=5,
                tracks_saved=4,
                tracks_indexed=3,
                rate_limited=False,
            )

    sel_container.fetch_catalog_metadata = RecordingFetchMeta()
    await sel_mgr.start(
        "fetch-metadata",
        {"seed_names": ["Earth, Wind & Fire"], "auto_index": True, "artists_limit": 50},
    )
    await sel_mgr.wait()
    fm_snap = sel_mgr.snapshot()
    assert fm_snap is not None
    assert fm_snap["total"] == 1
    assert fm_snap["result"]["tracks_indexed"] == 3
    assert fm_calls[-1]["seed_names"] == ("Earth, Wind & Fire",)
    assert fm_calls[-1]["auto_index"] is True

    # 5. stream_events ServerSentEvent(event=None), late-joiner state + terminal, & heartbeat
    late_events = [ev async for ev in sel_mgr.stream_events(FakeRequest())]
    assert len(late_events) == 2
    assert all(isinstance(ev, ServerSentEvent) and ev.event is None for ev in late_events)
    assert late_events[0].data["type"] == "state"
    assert late_events[1].data["type"] == "done"

    hb_mgr = make_manager(make_container())
    orig_hb = jm_mod._HEARTBEAT_SECONDS
    jm_mod._HEARTBEAT_SECONDS = 0.02
    try:
        hb_stream = hb_mgr.stream(FakeRequest())
        _ = await hb_stream.__anext__()  # state
        hb_frame = await hb_stream.__anext__()
        hb_event = parse_frame(hb_frame)
        assert hb_event is not None
        assert hb_event["type"] == "heartbeat"
        assert isinstance(hb_event["ts"], (int, float))
        assert "data: null" not in hb_frame
        hb_mgr.close_streams()
        with pytest.raises(StopAsyncIteration):
            await hb_stream.__anext__()
    finally:
        jm_mod._HEARTBEAT_SECONDS = orig_hb

    # 6. start_pilot_import checks _source_byte_length > 0 and closes SpooledTemporaryFile on shutdown
    with SpooledTemporaryFile(max_size=1024, mode="w+b") as empty_spool, pytest.raises(
        JobParamError, match="empty"
    ):
        await make_manager(make_container()).start_pilot_import(
            results_bytes=empty_spool
        )

    with SpooledTemporaryFile(max_size=1024, mode="w+b") as live_spool:
        live_spool.write(b"{}")
        live_spool.seek(0)
        close_mgr = make_manager(make_container())
        close_mgr._pilot_import_payload = (live_spool, None, 16)
        close_mgr._close_pilot_import_payload()
        assert live_spool.closed is True


async def test_analyze_set_job_acquires_catalog_write_lock() -> None:
    container = make_container()
    lock_ops: list[str] = []
    held = False
    held_during_execute: list[bool] = []

    class _SpyLock:
        def acquire(self, op: str, **_kwargs: Any) -> Any:
            class _Ctx:
                async def __aenter__(self_inner) -> None:
                    nonlocal held
                    lock_ops.append(op)
                    held = True

                async def __aexit__(self_inner, *exc: object) -> None:
                    nonlocal held
                    held = False

            return _Ctx()

    container.catalog_write_lock = _SpyLock()
    orig_exec = container.analyze_dj_set.execute

    async def _wrapped_exec(*args: Any, **kwargs: Any) -> Any:
        held_during_execute.append(held)
        return await orig_exec(*args, **kwargs)

    container.analyze_dj_set.execute = _wrapped_exec
    manager = make_manager(container)

    await manager.start(
        "analyze-set",
        {"source": "https://youtube.test/watch?v=1"},
    )
    await manager.wait()

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "done"
    assert lock_ops == ["job:analyze-set"]
    assert held_during_execute == [True]


async def test_index_job_forwards_local_upgrade_only() -> None:
    container = make_container()
    preview_calls: list[dict[str, Any]] = []
    exec_calls: list[dict[str, Any]] = []
    orig_preview = container.track_repository.preview_index_queue

    async def _spy_preview(**kwargs: Any) -> Any:
        preview_calls.append(kwargs)
        return await orig_preview(**kwargs)

    async def _spy_exec(**kwargs: Any) -> Any:
        exec_calls.append(kwargs)
        return container.index_catalog.result if hasattr(container.index_catalog, "result") else type(
            "R",
            (),
            {
                "processed": 0,
                "failed": 0,
                "embedded_total": 0,
                "elapsed_seconds": 0.1,
                "tracks_per_minute": 0.0,
                "cold_start_seconds": 0.0,
                "input_wait_seconds": 0.0,
                "embed_call_seconds": 0.0,
                "persist_seconds": 0.0,
                "oom_retries": 0,
                "cpu_fallbacks": 0,
            },
        )()

    container.track_repository.preview_index_queue = _spy_preview
    container.index_catalog.execute = _spy_exec

    manager = make_manager(container)
    await manager.start("index", {"limit": 50, "local_upgrade_only": True})
    await manager.wait()

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "done"
    assert preview_calls[0]["local_upgrade_only"] is True
    assert exec_calls[0]["local_upgrade_only"] is True


async def test_download_tracks_job_auto_reindex_captures_only_new_downloads() -> None:
    from domain.use_cases.download_tracks import (
        BatchDownloadProgress,
        BatchDownloadResult,
    )

    container = make_container()
    reindex_calls: list[dict[str, Any]] = []

    async def _fake_download_many(track_ids, *, skip_existing=True, progress=None):
        del skip_existing
        # 1st skipped, 2nd downloaded, 3rd failed, 4th downloaded
        events = [
            BatchDownloadProgress(0, 4, 0, 0, 0, "Skip Track", phase="starting", stage="starting"),
            BatchDownloadProgress(1, 4, 0, 1, 0, "Skip Track", phase="completed", stage="downloading"),
            BatchDownloadProgress(2, 4, 1, 1, 0, "New A", phase="completed", stage="downloading"),
            BatchDownloadProgress(3, 4, 1, 1, 1, "Broken", phase="completed", stage="downloading"),
            BatchDownloadProgress(4, 4, 2, 1, 1, "New B", phase="completed", stage="downloading"),
        ]
        if progress is not None:
            for ev in events:
                progress(ev)
        return BatchDownloadResult(
            total=len(track_ids),
            downloaded=2,
            skipped=1,
            failed=1,
            errors=("Broken: boom",),
        )

    async def _spy_exec(**kwargs: Any) -> Any:
        reindex_calls.append(kwargs)
        return type("R", (), {"processed": 2, "failed": 0})()

    container.download_tracks.download_many = _fake_download_many
    container.index_catalog.execute = _spy_exec

    manager = make_manager(container)
    await manager.start(
        "download-tracks",
        {"track_ids": ["t:skip", "t:new-a", "t:broken", "t:new-b"]},
    )
    await manager.wait()

    snapshot = manager.snapshot()
    assert snapshot is not None
    assert snapshot["status"] == "done"
    assert len(reindex_calls) == 1
    assert list(reindex_calls[0]["track_ids"]) == ["t:new-a", "t:new-b"]
    assert reindex_calls[0]["reindex"] is True
    assert reindex_calls[0]["limit"] == 2
    assert snapshot["result"]["reindexed"] == 2
    assert snapshot["result"]["reindex_failed"] == 0


async def test_download_tracks_job_auto_reindex_false_skips_and_errors_nonfatal() -> None:
    from domain.use_cases.download_tracks import (
        BatchDownloadProgress,
        BatchDownloadResult,
    )

    container = make_container()
    reindex_calls: list[dict[str, Any]] = []

    async def _fake_download_many(track_ids, *, skip_existing=True, progress=None):
        del skip_existing
        if progress is not None:
            progress(BatchDownloadProgress(1, 1, 1, 0, 0, "New A", phase="completed", stage="downloading"))
        return BatchDownloadResult(total=len(track_ids), downloaded=1, skipped=0, failed=0, errors=())

    async def _boom_exec(**kwargs: Any) -> Any:
        reindex_calls.append(kwargs)
        raise RuntimeError("GPU unavailable")

    container.download_tracks.download_many = _fake_download_many
    container.index_catalog.execute = _boom_exec

    # Case 1: auto_reindex=False skips completely
    manager = make_manager(container)
    await manager.start("download-tracks", {"track_ids": ["t:new-a"], "auto_reindex": False})
    await manager.wait()
    snap = manager.snapshot()
    assert snap is not None
    assert snap["status"] == "done"
    assert reindex_calls == []
    assert "reindexed" not in snap["result"]

    # Case 2: auto_reindex=True non-cancellation error does not fail download job
    manager2 = make_manager(container)
    await manager2.start("download-tracks", {"track_ids": ["t:new-a"], "auto_reindex": True})
    await manager2.wait()
    snap2 = manager2.snapshot()
    assert snap2 is not None
    assert snap2["status"] == "done"
    assert len(reindex_calls) == 1
    assert "GPU unavailable" in snap2["result"]["reindex_error"]


async def test_task_5_job_manager_finalization_memory_eta_and_broadcast() -> None:
    import time
    from types import SimpleNamespace

    import presentation.api.job_manager as jm_mod
    from domain.use_cases.build_seed_list import BuildSeedListResult
    from domain.use_cases.crawl_itunes_seeds import CrawlITunesResult
    from domain.use_cases.fetch_artist_tracks import (
        FetchArtistProgress,
        FetchArtistResult,
    )
    from domain.use_cases.fetch_catalog_metadata import FetchMetadataResult

    assert jm_mod._HEARTBEAT_SECONDS == 10.0

    # 1. start() broadcasts state event immediately; memory hydrated on snapshot and terminal event; eta_seconds computed
    container = make_container()
    manager = make_manager(container)
    sub_stream = manager.stream(FakeRequest())
    assert parse_frame(await sub_stream.__anext__()) == {"type": "state", "job": None}

    await manager.start("seed-llm", {"genre": "Techno", "count": 20})
    events = [parse_frame(frame) async for frame in sub_stream]
    events = [ev for ev in events if ev is not None]
    assert events[0]["type"] == "state"
    assert events[0]["job"]["kind"] == "seed-llm"
    progress_ev = [ev for ev in events if ev["type"] == "progress"]
    assert len(progress_ev) >= 2
    assert progress_ev[0]["job"]["total"] == 20
    assert progress_ev[0]["job"]["processed"] == 0
    assert progress_ev[-1]["job"]["processed"] == 5
    done_ev = events[-1]
    assert done_ev["type"] == "done"
    assert done_ev["job"]["memory"]["vram_total_mb"] == 6144
    assert done_ev["job"]["message"]
    snap = manager.snapshot()
    assert snap is not None and snap["memory"]["vram_total_mb"] == 6144

    # Rolling eta_seconds inside _progress()
    manager._started_monotonic = time.monotonic() - 5.0
    manager._progress(
        manager._job,
        stage="indexing",
        processed=2,
        total=10,
        message="working",
    )
    assert manager._job.telemetry is not None
    assert manager._job.telemetry["eta_seconds"] > 0.0
    manager._progress(
        manager._job,
        stage="indexing",
        processed=2,
        total=10,
        message="custom",
        telemetry={"eta_seconds": 42.5},
    )
    assert manager._job.telemetry["eta_seconds"] == 42.5
    manager._progress(
        manager._job,
        stage="indexing",
        processed=10,
        total=10,
        message="complete",
    )
    assert manager._job.telemetry["eta_seconds"] == 0.0
    # _emit_final clears stale positive eta_seconds on terminal done
    manager._job._final_emitted = False
    manager._job.status = "done"
    manager._job.telemetry = {"eta_seconds": 17.5}
    manager._emit_final(manager._job)
    assert manager._job.telemetry["eta_seconds"] == 0.0
    # stream_events hydrates cached memory via self.snapshot()
    manager._job.memory = None
    assert manager._cached_memory is not None
    hydrated_stream = manager.stream_events(FakeRequest())
    first_ev = await hydrated_stream.__anext__()
    assert first_ev.data["job"]["memory"]["vram_total_mb"] == 6144

    # 2. _run_seed_crawl reports new_pending/already_known and clear message
    class _DetailedSeedBuilder:
        def __init__(self, new_pending: int, already_known: int) -> None:
            self._new_pending = new_pending
            self._already_known = already_known

        async def execute(self, **kwargs: Any) -> BuildSeedListResult:
            del kwargs
            return BuildSeedListResult(
                discovered=self._new_pending + self._already_known,
                llm_generated=0,
                written=self._new_pending + self._already_known,
                electronic_total=10,
                general_total=0,
                new_pending=self._new_pending,
                already_known=self._already_known,
            )

    c_crawl = make_container()
    c_crawl.build_seed_list = _DetailedSeedBuilder(new_pending=0, already_known=12)
    m_crawl = make_manager(c_crawl)
    await m_crawl.start("seed-crawl", {"electronic_limit": 12, "general_limit": 0})
    await m_crawl.wait()
    sc_snap = m_crawl.snapshot()
    assert sc_snap is not None
    assert sc_snap["result"]["new_pending"] == 0
    assert sc_snap["result"]["already_known"] == 12
    assert "0 new pending" in sc_snap["message"]
    assert "12" in sc_snap["message"]

    # 3. _run_fetch_metadata: tracks_staged, processed/failed/total, explicit index_progress, messages
    fm_seen_kwargs: list[dict[str, Any]] = []
    fm_seen_messages: list[str] = []

    class _DetailedFetchMeta:
        def __init__(self, result: FetchMetadataResult) -> None:
            self._result = result

        async def execute(self, **kwargs: Any) -> FetchMetadataResult:
            fm_seen_kwargs.append(kwargs)
            if kwargs.get("progress") is not None and self._result.artists_processed > 0:
                kwargs["progress"](SimpleNamespace(name="Real Artist"), 1, 1)
            if kwargs.get("index_progress") is not None:
                kwargs["index_progress"](SimpleNamespace(processed=2, failed=0))
            return self._result

    c_fm = make_container()
    c_fm.fetch_catalog_metadata = _DetailedFetchMeta(
        FetchMetadataResult(
            artists_processed=3,
            artists_failed=1,
            artists_skipped=0,
            tracks_found=20,
            tracks_saved=5,
            tracks_staged=2,
            tracks_indexed=2,
            rate_limited=False,
        )
    )
    m_fm = make_manager(c_fm)
    fm_stream = m_fm.stream(FakeRequest())
    await fm_stream.__anext__()
    await m_fm.start("fetch-metadata", {"artists_limit": 10, "auto_index": True})
    async for frame in fm_stream:
        ev = parse_frame(frame)
        if ev and ev["type"] == "progress":
            fm_seen_messages.append(ev["job"]["message"])
    fm_snap = m_fm.snapshot()
    assert fm_snap is not None
    assert callable(fm_seen_kwargs[-1].get("index_progress"))
    assert all("Real Artist" not in msg or "Indexing audio" not in msg for msg in fm_seen_messages)
    assert fm_snap["processed"] == 3
    assert fm_snap["failed"] == 1
    assert fm_snap["total"] == 4
    assert fm_snap["result"]["tracks_staged"] == 2
    assert "5 saved" in fm_snap["message"] and "2 staged" in fm_snap["message"]

    c_fm_empty = make_container()
    c_fm_empty.fetch_catalog_metadata = _DetailedFetchMeta(
        FetchMetadataResult(0, 0, 0, 0, 0, tracks_staged=0, rate_limited=False)
    )
    m_fm_empty = make_manager(c_fm_empty)
    await m_fm_empty.start("fetch-metadata", {"artists_limit": 10})
    await m_fm_empty.wait()
    assert "No eligible pending seeds" in (m_fm_empty.snapshot() or {})["message"]

    # 4. _run_seed_itunes: tracks_staged, rate_limited, stage='rate-limited', processed=terms_processed
    class _RateLimitedItunesCrawler:
        async def execute(self, **kwargs: Any) -> CrawlITunesResult:
            del kwargs
            return CrawlITunesResult(
                terms_processed=1,
                terms_failed=2,
                tracks_found=20,
                tracks_saved=10,
                artists_discovered=5,
                tracks_staged=4,
                rate_limited=True,
            )

    c_si = make_container()
    c_si.crawl_itunes_seeds = _RateLimitedItunesCrawler()
    m_si = make_manager(c_si)
    await m_si.start("seed-itunes", {"terms": ["techno", "drumcode"]})
    await m_si.wait()
    si_snap = m_si.snapshot()
    assert si_snap is not None
    assert si_snap["stage"] == "rate-limited"
    assert si_snap["processed"] == 1
    assert si_snap["failed"] == 2
    assert si_snap["result"]["tracks_staged"] == 4
    assert si_snap["result"]["rate_limited"] is True
    assert si_snap["message"]

    # 5. _run_fetch_artist: partial failure doesn't abort batch, no premature done stage, tracks_staged & artists_failed
    class _PartialFetchArtist:
        async def execute(self, artist_name: str, **kwargs: Any) -> FetchArtistResult:
            progress = kwargs.get("progress")
            if progress is not None:
                progress(FetchArtistProgress("done", artist_name, 1, 1, "inner done"))
            if artist_name == "Broken":
                raise RuntimeError("iTunes boom")
            return FetchArtistResult(
                artist=artist_name,
                tracks_found=6,
                tracks_saved=4,
                tracks_indexed=0,
                related_seeds_found=0,
                tracks_staged=2,
            )

    c_fa = make_container()
    c_fa.fetch_artist_tracks = _PartialFetchArtist()
    m_fa = make_manager(c_fa)
    fa_stream = m_fa.stream(FakeRequest())
    await fa_stream.__anext__()
    await m_fa.start("fetch-artist", {"artists": ["Broken", "Good DJ"], "auto_index": False})
    fa_progress_stages: list[str] = []
    async for frame in fa_stream:
        ev = parse_frame(frame)
        if ev and ev["type"] == "progress":
            fa_progress_stages.append(ev["job"]["stage"])
    fa_snap = m_fa.snapshot()
    assert fa_snap is not None
    assert "done" not in fa_progress_stages
    assert fa_snap["status"] == "done"
    assert fa_snap["stage"] == "done"
    assert fa_snap["processed"] == 2
    assert fa_snap["failed"] == 1
    assert fa_snap["result"]["artists_processed"] == 1
    assert fa_snap["result"]["artists_failed"] == 1
    assert fa_snap["result"]["tracks_staged"] == 2
    assert fa_snap["message"]

    # 6. _run_index: blacklist_repository, retry_failed, preview_index_queue on global reindex, worker/batch result keys
    idx_factory_calls: list[dict[str, Any]] = []
    idx_exec_calls: list[dict[str, Any]] = []
    preview_calls: list[dict[str, Any]] = []

    class _SpyIdx(FakeIndexCatalog):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            idx_factory_calls.append(kwargs)

        async def execute(self, **kwargs: Any) -> Any:
            idx_exec_calls.append(kwargs)
            return SimpleNamespace(
                processed=2,
                failed=0,
                embedded_total=2,
                elapsed_seconds=1.0,
                tracks_per_minute=120.0,
                cold_start_seconds=0.1,
                input_wait_seconds=0.1,
                embed_call_seconds=0.5,
                persist_seconds=0.1,
                effective_cpu_workers=8,
                effective_decode_workers=24,
                window_batch_sizes=(24, 32),
                oom_retries=0,
                cpu_fallbacks=0,
            )

    c_idx = make_container()
    orig_preview = c_idx.track_repository.preview_index_queue

    async def _spy_prev(**kwargs: Any) -> Any:
        preview_calls.append(kwargs)
        return await orig_preview(**kwargs)

    c_idx.track_repository.preview_index_queue = _spy_prev
    m_idx = make_manager(c_idx, index_factory=_SpyIdx)
    await m_idx.start("index", {"limit": 10, "turbo": True, "reindex": True, "retry_failed": True})
    await m_idx.wait()
    idx_snap = m_idx.snapshot()
    assert idx_snap is not None
    assert preview_calls and preview_calls[-1]["reindex"] is True
    assert idx_factory_calls[-1].get("blacklist_repository") is c_idx.blacklist_repository
    assert idx_exec_calls[-1]["retry_failed"] is True
    assert idx_snap["result"]["effective_cpu_workers"] == 8
    assert idx_snap["result"]["effective_decode_workers"] == 24
    assert idx_snap["result"]["window_batch_sizes"] == [24, 32]
    assert idx_snap["stage"] == "done"
    assert "Indexed 2" in idx_snap["message"]

    # 7. _run_download_tracks sets stage="done" and message directly (preserving progress events)
    c_dl = make_container()
    m_dl = make_manager(c_dl)
    dl_stream = m_dl.stream(FakeRequest())
    await dl_stream.__anext__()
    await m_dl.start("download-tracks", {"track_ids": ["itunes:1", "itunes:2"]})
    dl_progress = []
    async for frame in dl_stream:
        ev = parse_frame(frame)
        if ev and ev["type"] == "progress":
            dl_progress.append(ev)
    assert dl_progress[-1]["job"]["stage"] == "re-indexing local audio"
    dl_snap = m_dl.snapshot()
    assert dl_snap is not None
    assert dl_snap["stage"] == "done"
    assert "2 re-indexed" in dl_snap["message"]


async def test_turbo_forwards_style_embedder_and_maest_backfill_sizes_total() -> None:
    from types import SimpleNamespace

    container = make_container()
    sentinel_maest = object()
    container.maest_embedder = sentinel_maest
    captured_factory: list[dict[str, Any]] = []
    captured_exec: list[dict[str, Any]] = []

    class _SpyMaestIdx:
        def __init__(self, **kwargs: Any) -> None:
            captured_factory.append(kwargs)

        async def execute(self, **kwargs: Any) -> Any:
            captured_exec.append(kwargs)
            return SimpleNamespace(
                processed=4,
                failed=0,
                embedded_total=4,
                elapsed_seconds=1.0,
                tracks_per_minute=240.0,
                cold_start_seconds=0.1,
                input_wait_seconds=0.1,
                embed_call_seconds=0.6,
                persist_seconds=0.1,
                oom_retries=0,
                cpu_fallbacks=0,
                effective_cpu_workers=8,
                effective_decode_workers=24,
                window_batch_sizes=[8],
            )

    async def _maest_pending(*, max_failures: int = 3) -> int:
        del max_failures
        return 42

    container.track_repository.count_maest_pending = _maest_pending  # type: ignore[method-assign]
    manager = make_manager(container, index_factory=_SpyMaestIdx)

    await manager.start("index", {"limit": 0, "turbo": True, "maest_backfill_only": True})
    await manager.wait()

    snap = manager.snapshot()
    assert snap is not None
    assert snap["status"] == "done"
    assert snap["total"] == 42
    assert captured_factory[-1]["style_embedder"] is sentinel_maest
    assert captured_exec[-1]["maest_backfill_only"] is True

    # Incompatible scope flags rejected synchronously
    with pytest.raises(JobParamError, match="maest_backfill_only"):
        await manager.start("index", {"maest_backfill_only": True, "artists": ["Solomun"]})
    with pytest.raises(JobParamError, match="maest_backfill_only"):
        await manager.start("index", {"maest_backfill_only": True, "liked_only": True})





