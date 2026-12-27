"""Phase C Mandatory Disposable Storage & Two-Process Proof Suite (Hard Gate).

All tests operate strictly inside ``tmp_path`` (disposable SQLite, LanceDB,
Colab ZIPs, and spawned Python subprocesses) and never touch live storage.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import time
import tracemalloc
import zipfile
from pathlib import Path

import pytest

from data.colab_pilot.bundle import (
    ColabExportLedgerStore,
    export_upload_bundle_from_repo,
    import_results_bundle_to_repo,
)
from data.colab_pilot.results_format import (
    EXPECTED_DTYPE,
    EXPECTED_MUQ_LARGE_DIMENSION,
    EXPECTED_MUQ_LARGE_MODEL_ID,
    EXPECTED_MUQ_LARGE_REVISION,
    EXPECTED_MUQ_MULAN_DIMENSION,
    EXPECTED_MUQ_MULAN_MODEL_ID,
    EXPECTED_MUQ_MULAN_REVISION,
    MULTI_RESULT_FORMAT_VERSION,
)
from data.datasources.local.lancedb_client import LanceDBClient
from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.blacklist_repository import SQLiteBlacklistRepository
from data.repositories.cleanup_run_repository import SQLiteCleanupRunRepository
from data.repositories.liked_artist_repository import SQLiteLikedArtistRepository
from data.repositories.planned_set_repository import SQLitePlannedSetRepository
from data.repositories.seed_repository import SQLiteSeedRepository
from data.repositories.staged_review_repository import SQLiteStagedReviewRepository
from data.repositories.track_repository import HybridTrackRepository
from data.repositories.write_lock import CrossProcessCatalogWriteLock
from domain.entities.set_plan import PlannedSet
from domain.entities.track import Track
from domain.interfaces.repositories import (
    AmbiguousExportAttributionError,
    CatalogWriteBusyError,
    CleanupDriftError,
    CleanupProtectedError,
    CleanupStateError,
    ColabProtectionUnavailableError,
    DirtyCleanupRecoveryError,
)
from domain.use_cases.crawl_itunes_seeds import CrawlITunesSeeds
from domain.use_cases.manage_catalog import BulkCleanupCriteria, ManageCatalog
from domain.value_objects.audio_features import EmbeddingVector

_BACKEND_SRC = str(Path(__file__).resolve().parents[2] / "src")


def _vec(seed_idx: int) -> EmbeddingVector:
    arr = [0.0] * 512
    arr[seed_idx % 512] = 1.0
    return EmbeddingVector(values=tuple(arr))


def _build_results_zip(
    manifest_sha: str,
    track_ids: list[str],
    *,
    export_id: str | None = None,
    fail_last: bool = False,
) -> bytes:
    records = []
    for idx, tid in enumerate(track_ids):
        if fail_last and idx == len(track_ids) - 1:
            records.append(
                {
                    "track_id": tid,
                    "status": "error",
                    "error": "simulated colab error",
                }
            )
        else:
            mulan_vec = [0.0] * 512
            mulan_vec[0] = 1.0
            large_vec = [0.0] * 1024
            large_vec[0] = 1.0
            records.append(
                {
                    "track_id": tid,
                    "status": "ok",
                    "muq_mulan_embedding": mulan_vec,
                    "muq_large_embedding": large_vec,
                }
            )
    batch_payload: dict[str, object] = {
        "format_version": MULTI_RESULT_FORMAT_VERSION,
        "engine": "muq",
        "manifest_sha256": manifest_sha,
        "manifest_track_count": len(track_ids),
        "models": {
            "muq_mulan": {
                "model_id": EXPECTED_MUQ_MULAN_MODEL_ID,
                "model_revision": EXPECTED_MUQ_MULAN_REVISION,
                "embedding_dimension": EXPECTED_MUQ_MULAN_DIMENSION,
                "dtype": EXPECTED_DTYPE,
                "pooling": "audio_head|uniform_l2",
            },
            "muq_large": {
                "model_id": EXPECTED_MUQ_LARGE_MODEL_ID,
                "model_revision": EXPECTED_MUQ_LARGE_REVISION,
                "embedding_dimension": EXPECTED_MUQ_LARGE_DIMENSION,
                "dtype": EXPECTED_DTYPE,
                "pooling": "last_4|uniform_l2",
            },
        },
        "preprocessing": {
            "sample_rate": 24_000,
            "channels": 1,
            "window_seconds": 10,
            "window_pooling": "uniform_l2",
        },
        "runtime": {"device": "cuda", "elapsed_seconds": 1.0},
        "outcomes": records,
    }
    if export_id is not None:
        batch_payload["export_id"] = export_id
    index_payload: dict[str, object] = {
        "format_version": MULTI_RESULT_FORMAT_VERSION,
        "engine": "muq",
        "batches": [
            {
                "batch_file": "batch_0000.json",
                "manifest_sha256": manifest_sha,
            }
        ],
    }
    if export_id is not None:
        index_payload["export_id"] = export_id
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("results_index.json", json.dumps(index_payload))
        zf.writestr("batch_0000.json", json.dumps(batch_payload))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_proof_truth_table_whole_artist_scope_drift_and_safe_blocking(
    tmp_path: Path,
) -> None:
    sqlite = SQLiteClient(tmp_path / "proof1.db")
    vectors = LanceDBClient(tmp_path / "lancedb1", vector_dimension=512)
    await sqlite.connect()
    await vectors.connect()
    try:
        bl_repo = SQLiteBlacklistRepository(sqlite)
        liked_repo = SQLiteLikedArtistRepository(sqlite)
        seed_repo = SQLiteSeedRepository(sqlite, blacklist=bl_repo)
        planned_repo = SQLitePlannedSetRepository(sqlite)
        run_repo = SQLiteCleanupRunRepository(sqlite)
        colab_store = ColabExportLedgerStore(
            sqlite, tmp_path / ".colab_pilot_manifests.json"
        )
        lock = CrossProcessCatalogWriteLock(sqlite, tmp_path / "catalog.write.lock")
        track_repo = HybridTrackRepository(sqlite, vectors, blacklist=bl_repo)
        manage = ManageCatalog(
            track_repository=track_repo,
            seed_repository=seed_repo,
            blacklist_repository=bl_repo,
            liked_artist_repository=liked_repo,
            cleanup_run_repository=run_repo,
            colab_work_tracker=colab_store,
            write_lock=lock,
        )

        # Seed taste profile with a local track aligned on axis 0
        await liked_repo.like("Taste Anchor")
        await track_repo.upsert_many(
            [
                Track(
                    id="local:anchor",
                    title="Anchor",
                    artist="Taste Anchor",
                    genre="Techno",
                    source="local",
                    local_path="C:/music/anchor.mp3",
                    release_year=2023,
                    embedding=_vec(0),
                ),
                # 0 indexed -> deleted with include_unindexed=True
                Track(
                    id="u0",
                    title="Unindexed",
                    artist="Zero Indexed",
                    genre="Techno",
                    source="itunes",
                    release_year=2022,
                ),
                # 1 indexed sparse -> spared even if score is low
                Track(
                    id="s1",
                    title="Sparse Low",
                    artist="One Sparse",
                    genre="Techno",
                    source="itunes",
                    release_year=2022,
                    embedding=_vec(1),  # orthogonal -> ~0% taste
                ),
                # 3 indexed low -> deleted
                Track(
                    id="low1",
                    title="Low 1",
                    artist="Three Low",
                    genre="Techno",
                    source="itunes",
                    release_year=2022,
                    embedding=_vec(1),
                ),
                Track(
                    id="low2",
                    title="Low 2",
                    artist="Three Low",
                    genre="Techno",
                    source="itunes",
                    release_year=2022,
                    embedding=_vec(1),
                ),
                Track(
                    id="low3",
                    title="Low 3",
                    artist="Three Low",
                    genre="Techno",
                    source="itunes",
                    release_year=2022,
                    embedding=_vec(1),
                ),
                # Planned set protected artist
                Track(
                    id="ps1",
                    title="Planned",
                    artist="Planned Artist",
                    genre="Pop",
                    source="itunes",
                    release_year=2022,
                ),
                # Safe blocking pair: "DJ Alpha" (Techno) survives, "DJ Alpha!" (Pop) deleted
                Track(
                    id="alpha_ok",
                    title="Keep Alpha",
                    artist="DJ Alpha",
                    genre="Techno",
                    source="itunes",
                    release_year=2023,
                    embedding=_vec(0),
                ),
                Track(
                    id="alpha_drop",
                    title="Drop Alpha Bang",
                    artist="DJ Alpha!",
                    genre="Pop",
                    source="itunes",
                    release_year=2023,
                ),
            ]
        )
        await planned_repo.save(
            PlannedSet(id=None, name="Main Set", track_ids=("ps1",))
        )

        # 1. Truth table preview: cutoff=40, min_evidence=3, include_unindexed=True
        p_truth = await manage.prepare_cleanup_preview(
            BulkCleanupCriteria(
                max_taste_percent=40.0,
                min_taste_evidence=3,
                include_unindexed=True,
                excluded_artists=("DJ Alpha!", "Planned Artist"),
            )
        )
        assert {a.artist for a in p_truth.sample_artists} == {
            "Zero Indexed",
            "Three Low",
        }
        assert p_truth.preview_id is not None and p_truth.preview_digest is not None

        # Flipping blacklist choice without new preview digest must fail
        with pytest.raises(CleanupStateError):
            await manage.execute_cleanup_run(
                p_truth.preview_id,
                expected_preview_digest=p_truth.preview_digest,
                blacklist_override=False,
            )

        res_truth = await manage.execute_cleanup_run(
            p_truth.preview_id,
            expected_preview_digest=p_truth.preview_digest,
        )
        assert res_truth.tracks_deleted == 4  # u0 + low1..3
        assert await track_repo.get_by_id("s1") is not None
        assert await track_repo.get_by_id("alpha_ok") is not None

        # 2. Safe blocking: "DJ Alpha!" (Pop) deleted while "DJ Alpha" (Techno) survives -> block withheld
        p_pop = await manage.prepare_cleanup_preview(
            BulkCleanupCriteria(genre="Pop", protect_planned_sets=True)
        )
        assert {a.artist for a in p_pop.sample_artists} == {"DJ Alpha!"}
        assert p_pop.protected_planned_set_tracks >= 1
        assert p_pop.preview_id is not None and p_pop.preview_digest is not None
        res_pop = await manage.execute_cleanup_run(
            p_pop.preview_id, expected_preview_digest=p_pop.preview_digest
        )
        assert res_pop.tracks_deleted == 1
        assert res_pop.blacklisted_count == 0
        assert res_pop.blocks_withheld == 1
        assert res_pop.withheld_artists == ("DJ Alpha!",)
        assert await bl_repo.count(kind="artist") == 2  # only Zero Indexed & Three Low, never DJ Alpha!

        # 3. Post-preview drift check
        await track_repo.upsert_many(
            [Track(id="drift_1", title="D1", artist="Drift Guy", genre="Rock")]
        )
        p_drift = await manage.prepare_cleanup_preview(BulkCleanupCriteria(genre="Rock"))
        assert p_drift.preview_id is not None and p_drift.preview_digest is not None
        await track_repo.upsert_many(
            [Track(id="drift_2", title="D2", artist="Drift Guy", genre="Rock")]
        )
        with pytest.raises(CleanupDriftError):
            await manage.execute_cleanup_run(
                p_drift.preview_id, expected_preview_digest=p_drift.preview_digest
            )
    finally:
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_proof_two_process_lock_pause_crash_recovery_and_cross_process_blacklist_cache(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "two_proc.db"
    lancedb_dir = tmp_path / "lancedb_two"
    lock_path = tmp_path / "catalog.write.lock"
    ready_flag = tmp_path / "holder.ready"
    release_flag = tmp_path / "holder.release"

    sqlite = SQLiteClient(db_path)
    vectors = LanceDBClient(lancedb_dir, vector_dimension=512)
    await sqlite.connect()
    await vectors.connect()
    env = {**os.environ, "PYTHONPATH": _BACKEND_SRC}
    try:
        bl_repo = SQLiteBlacklistRepository(sqlite)
        seed_repo = SQLiteSeedRepository(sqlite, blacklist=bl_repo)
        track_repo = HybridTrackRepository(sqlite, vectors, blacklist=bl_repo)
        run_repo = SQLiteCleanupRunRepository(sqlite)
        lock = CrossProcessCatalogWriteLock(sqlite, lock_path)
        manage = ManageCatalog(
            track_repository=track_repo,
            seed_repository=seed_repo,
            blacklist_repository=bl_repo,
            cleanup_run_repository=run_repo,
            write_lock=lock,
        )

        # Warm blacklist cache in Process A
        assert "artist z" not in await bl_repo.get_blocked_artist_keys()

        # 1. Spawn paused holder Process B holding catalog.write.lock
        holder_code = f"""
import asyncio, time
from pathlib import Path
from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.write_lock import CrossProcessCatalogWriteLock

async def main():
    s = SQLiteClient(Path({str(db_path)!r}))
    await s.connect()
    try:
        lk = CrossProcessCatalogWriteLock(s, Path({str(lock_path)!r}))
        async with lk.acquire("index"):
            Path({str(ready_flag)!r}).write_text("ready")
            while not Path({str(release_flag)!r}).exists():
                await asyncio.sleep(0.05)
    finally:
        await s.close()

asyncio.run(main())
"""
        proc = await asyncio.to_thread(
            subprocess.Popen,
            [sys.executable, "-c", holder_code],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        deadline = time.monotonic() + 10.0
        while not ready_flag.exists():
            if proc.poll() is not None:
                raise RuntimeError(f"Holder exited early: {proc.stderr.read().decode()}")
            assert time.monotonic() < deadline, "Timed out waiting for holder ready"
            await asyncio.sleep(0.05)

        # Even after waiting >0.5s, Process A must fail immediately with CatalogWriteBusyError (no lease expiry!)
        await asyncio.sleep(0.5)
        with pytest.raises(CatalogWriteBusyError):
            async with lock.acquire("cleanup"):
                pass

        # Signal release -> Process A acquires cleanly
        release_flag.write_text("go")
        proc.wait(timeout=10)
        assert proc.returncode == 0
        async with lock.acquire("cleanup"):
            pass

        # 2. Hard-kill holder while dirty cleanup_runs row exists -> DirtyCleanupRecoveryError
        await track_repo.upsert_many(
            [Track(id="k1", title="Kill Me", artist="Crash Artist", genre="Pop")]
        )
        p_crash = await manage.prepare_cleanup_preview(BulkCleanupCriteria(genre="Pop"))
        assert p_crash.preview_id is not None
        await run_repo.claim_run_for_execution(p_crash.preview_id)
        await run_repo.set_phase(p_crash.preview_id, phase="deleting_tracks")

        ready_flag.unlink(missing_ok=True)
        kill_code = f"""
import asyncio
from pathlib import Path
from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.write_lock import CrossProcessCatalogWriteLock

async def main():
    s = SQLiteClient(Path({str(db_path)!r}))
    await s.connect()
    lk = CrossProcessCatalogWriteLock(s, Path({str(lock_path)!r}))
    async with lk.acquire("cleanup_retry"):
        Path({str(ready_flag)!r}).write_text("ready")
        await asyncio.sleep(30)

asyncio.run(main())
"""
        proc2 = await asyncio.to_thread(
            subprocess.Popen, [sys.executable, "-c", kill_code], env=env
        )
        deadline = time.monotonic() + 10.0
        while not ready_flag.exists():
            assert time.monotonic() < deadline
            await asyncio.sleep(0.05)
        proc2.kill()
        proc2.wait(timeout=5)
        await asyncio.sleep(0.1)

        # OS released lock immediately on kill(); normal ops blocked by DirtyCleanupRecoveryError
        with pytest.raises(DirtyCleanupRecoveryError):
            async with lock.acquire("index"):
                pass

        # cleanup_retry is allowed and completes recovery
        resumed = await manage.retry_cleanup_run(p_crash.preview_id)
        assert resumed.resumed is True
        assert resumed.tracks_deleted == 1

        # 3. Real two-process blacklist cache_revisions invalidation
        bl_proc_code = f"""
import asyncio
from pathlib import Path
from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.blacklist_repository import SQLiteBlacklistRepository
from domain.entities.track import BlacklistEntry

async def main():
    s = SQLiteClient(Path({str(db_path)!r}))
    await s.connect()
    try:
        repo = SQLiteBlacklistRepository(s)
        await repo.add(
            BlacklistEntry(
                id=None,
                kind="artist",
                normalized_key="artist z",
                display_name="Artist Z",
                reason="cross-proc",
            )
        )
    finally:
        await s.close()

asyncio.run(main())
"""
        res_bl = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-c", bl_proc_code],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert res_bl.returncode == 0, res_bl.stderr

        # Warm Process A sees "artist z" on its VERY NEXT call without restart!
        assert "artist z" in await bl_repo.get_blocked_artist_keys()
    finally:
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_proof_colab_ambiguous_shared_batch_pre_upgrade_migration_and_lifecycle(
    tmp_path: Path,
) -> None:
    sqlite = SQLiteClient(tmp_path / "colab_proof.db")
    vectors = LanceDBClient(
        tmp_path / "lancedb_colab",
        table_name="muq_mulan_vectors",
        vector_dimension=512,
        include_embed_source=True,
    )
    large_vectors = LanceDBClient(
        tmp_path / "lancedb_colab",
        table_name="muq_large_vectors",
        vector_dimension=1024,
        include_embed_source=True,
    )
    await sqlite.connect()
    await vectors.connect()
    await large_vectors.connect()
    try:
        bl_repo = SQLiteBlacklistRepository(sqlite)
        seed_repo = SQLiteSeedRepository(sqlite, blacklist=bl_repo)
        track_repo = HybridTrackRepository(
            sqlite, vectors, blacklist=bl_repo, muq_large_vectors=large_vectors
        )
        run_repo = SQLiteCleanupRunRepository(sqlite)
        ledger_path = tmp_path / ".colab_pilot_manifests.json"
        colab_store = ColabExportLedgerStore(sqlite, ledger_path)
        manage = ManageCatalog(
            track_repository=track_repo,
            seed_repository=seed_repo,
            blacklist_repository=bl_repo,
            cleanup_run_repository=run_repo,
            colab_work_tracker=colab_store,
        )

        # 1. Export E1 (20 tracks -> B1 + B2) and E2 (first 10 tracks -> identical B1)
        tracks20 = [
            Track(
                id=f"itunes:c{i:02d}",
                title=f"Colab {i:02d}",
                artist="Colab Artist",
                genre="Techno",
                source="itunes",
                preview_url=f"https://audio-ssl.itunes.apple.com/c{i:02d}.m4a",
            )
            for i in range(20)
        ]
        await track_repo.upsert_many(tracks20)

        e1_res = await export_upload_bundle_from_repo(
            track_repo,
            total_limit=20,
            batch_size=10,
            manifest_ledger_path=ledger_path,
            colab_tracker=colab_store,
        )
        # Export E2 on first 10 tracks only
        await track_repo.delete_by_ids([f"itunes:c{i:02d}" for i in range(10, 20)])
        e2_res = await export_upload_bundle_from_repo(
            track_repo,
            total_limit=10,
            batch_size=10,
            manifest_ledger_path=ledger_path,
            colab_tracker=colab_store,
        )
        # Re-insert tracks 10..19
        await track_repo.upsert_many(tracks20[10:])

        assert e1_res.batch_shas[0] == e2_res.batch_shas[0]
        shared_sha = e1_res.batch_shas[0]

        # Single delete on protected track must raise CleanupProtectedError
        with pytest.raises(CleanupProtectedError):
            await manage.delete_track("itunes:c00")

        # Untagged B1 result shared by E1 and E2 -> AmbiguousExportAttributionError
        untagged_b1 = _build_results_zip(shared_sha, [f"itunes:c{i:02d}" for i in range(10)])
        with pytest.raises(AmbiguousExportAttributionError):
            await import_results_bundle_to_repo(
                track_repo,
                raw_bytes=untagged_b1,
                apply=True,
                manifest_ledger_path=ledger_path,
                storage_dir=tmp_path,
                colab_tracker=colab_store,
            )

        # Attaching E1 upload ZIP attributes strictly to E1 (E1 -> partial, E2 -> active)
        imp_e1 = await import_results_bundle_to_repo(
            track_repo,
            raw_bytes=untagged_b1,
            upload_bytes=e1_res.zip_bytes,
            apply=True,
            manifest_ledger_path=ledger_path,
            storage_dir=tmp_path,
            colab_tracker=colab_store,
        )
        assert imp_e1.imported == 10
        exports = {e.export_id: e for e in await colab_store.list_exports()}
        assert exports[e1_res.export_id].status == "partial"
        assert exports[e2_res.export_id].status == "active"

        # E2 tagged with its export_id completes E2 while tracks 10..19 stay protected by E1
        tagged_e2 = _build_results_zip(
            shared_sha,
            [f"itunes:c{i:02d}" for i in range(10)],
            export_id=e2_res.export_id,
        )
        await import_results_bundle_to_repo(
            track_repo,
            raw_bytes=tagged_e2,
            apply=True,
            manifest_ledger_path=ledger_path,
            storage_dir=tmp_path,
            colab_tracker=colab_store,
        )
        assert "itunes:c15" in await colab_store.list_outstanding_track_ids()

        # Discard E1 -> releases remaining protection
        assert await colab_store.discard_export(e1_res.export_id) is True
        assert "itunes:c15" not in await colab_store.list_outstanding_track_ids()

        # 2. Pre-upgrade v2 ledger migration before results arrive + corrupt ledger fail-closed
        sqlite2 = SQLiteClient(tmp_path / "legacy_mig.db")
        await sqlite2.connect()
        try:
            legacy_ledger = tmp_path / ".legacy_manifests.json"
            legacy_ledger.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "manifests": {"sha_legacy": {"track_ids": ["itunes:leg1"]}},
                        "exports": {},
                    }
                ),
                encoding="utf-8",
            )
            store2 = ColabExportLedgerStore(sqlite2, legacy_ledger)
            outstanding = await store2.list_outstanding_track_ids()
            assert "itunes:leg1" in outstanding

            corrupt_ledger = tmp_path / ".corrupt_manifests.json"
            corrupt_ledger.write_text("{not-valid-json", encoding="utf-8")
            store_bad = ColabExportLedgerStore(sqlite2, corrupt_ledger)
            # Clear migration flag to force reading corrupt ledger
            await sqlite2.execute(
                "DELETE FROM cache_revisions WHERE scope = 'colab_ledger_migrated'"
            )
            with pytest.raises(ColabProtectionUnavailableError):
                await store_bad.list_outstanding_track_ids()
        finally:
            await sqlite2.close()
    finally:
        await large_vectors.close()
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_proof_untrusted_crawl_staging_comma_artist_and_100k_streaming_memory(
    tmp_path: Path,
) -> None:
    sqlite = SQLiteClient(tmp_path / "scale100k.db")
    vectors = LanceDBClient(tmp_path / "lancedb_100k", vector_dimension=512)
    await sqlite.connect()
    await vectors.connect()
    try:
        bl_repo = SQLiteBlacklistRepository(sqlite)
        seed_repo = SQLiteSeedRepository(sqlite, blacklist=bl_repo)
        staged_repo = SQLiteStagedReviewRepository(sqlite)
        track_repo = HybridTrackRepository(sqlite, vectors, blacklist=bl_repo)
        run_repo = SQLiteCleanupRunRepository(sqlite)
        manage = ManageCatalog(
            track_repository=track_repo,
            seed_repository=seed_repo,
            blacklist_repository=bl_repo,
            cleanup_run_repository=run_repo,
        )

        # 1. Untrusted broad-tag crawl stages ONLY to staged_review_tracks (0 tracks, 0 seeds)
        class _FakeCrawlProvider:
            async def crawl_keyword(
                self,
                keyword: str,
                *,
                limit: int = 200,
                expand_compilations: bool = True,
            ):
                return (
                    Track(
                        id="itunes:broad_1",
                        title="Broad Dance Hit",
                        artist="Untrusted Crawl Artist",
                        genre="Dance",
                        release_year=2023,
                        source="itunes",
                        preview_url="https://example.com/broad.m4a",
                    ),
                )

        crawler = CrawlITunesSeeds(
            catalog_provider=_FakeCrawlProvider(),  # type: ignore[arg-type]
            seed_repository=seed_repo,
            track_repository=track_repo,
            staged_review_repository=staged_repo,
        )
        crawl_res = await crawler.execute(
            terms=("Dance",), tracks_per_term=5
        )
        assert crawl_res.tracks_staged == 1
        assert await track_repo.count() == 0
        assert await staged_repo.count() == 1

        # 2. 100,000-track disposable catalog selecting & deleting ALL 100,000 tracks (< 64 MiB peak)
        rows = [
            (
                f"itunes:{1000000000 + i}",
                f"Title {i}",
                f"فرقة الموسيقى الإلكترونية مع ضيف خاص {i // 10:05d}",
                f"artist_{i // 10:05d}|title_{i}",
                "Pop",
                "itunes",
                0,
            )
            for i in range(100_000)
        ]
        async with sqlite.transaction() as conn:
            await conn.executemany(
                """
                INSERT INTO tracks (id, title, artist, normalized_key, genre, source, is_embedded)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

        tracemalloc.start()
        try:
            preview = await manage.prepare_cleanup_preview(
                BulkCleanupCriteria(genre="Pop", blacklist=False)
            )
            assert preview.track_count == 100_000
            assert preview.artist_count == 10_000
            assert preview.preview_id is not None and preview.preview_digest is not None
            _, peak_preview = tracemalloc.get_traced_memory()

            tracemalloc.reset_peak()
            res = await manage.execute_cleanup_run(
                preview.preview_id, expected_preview_digest=preview.preview_digest
            )
            assert res.tracks_deleted == 100_000
            _, peak_exec = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        assert peak_preview < 64 * 1024 * 1024, f"Preview peak {peak_preview} >= 64 MiB"
        assert peak_exec < 64 * 1024 * 1024, f"Execute peak {peak_exec} >= 64 MiB"
    finally:
        await vectors.close()
        await sqlite.close()
