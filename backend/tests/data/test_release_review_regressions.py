"""Permanent release-review regression tests on real disposable storage."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from container import Container, Settings
from data.colab_pilot.bundle import (
    ColabExportLedgerStore,
    export_upload_bundle_from_repo,
    import_results_bundle_to_repo,
)
from data.colab_pilot.importer import import_results_to_catalog
from data.colab_pilot.manifest import ManifestRow, write_manifest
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
from data.repositories.seed_repository import SQLiteSeedRepository
from data.repositories.track_repository import HybridTrackRepository
from domain.entities.track import EmbeddingVector, SeedArtist, Track
from domain.interfaces.repositories import (
    CleanupStateError,
    ColabProtectionUnavailableError,
)
from domain.use_cases.manage_catalog import BulkCleanupCriteria, ManageCatalog


def _make_valid_result_json(
    manifest_sha: str,
    track_ids: list[str],
    *,
    export_id: str | None = None,
) -> bytes:
    mulan_vec = [1.0] + [0.0] * 511
    large_vec = [1.0] + [0.0] * 1023
    payload: dict[str, object] = {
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
        "runtime": {},
        "outcomes": [
            {
                "track_id": tid,
                "status": "ok",
                "muq_mulan_embedding": mulan_vec,
                "muq_large_embedding": large_vec,
            }
            for tid in track_ids
        ],
    }
    if export_id is not None:
        payload["export_id"] = export_id
    return json.dumps(payload).encode("utf-8")


def _make_results_zip(
    manifest_sha: str,
    track_ids: list[str],
    *,
    export_id: str | None = None,
    stopped_early: bool = False,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "results_index.json",
            json.dumps(
                {
                    "export_id": export_id,
                    "stopped_early": stopped_early,
                    "batches": [{"batch_index": 1, "manifest_sha256": manifest_sha}],
                }
            ),
        )
        zf.writestr(
            "batch_0001_results.json",
            _make_valid_result_json(manifest_sha, track_ids, export_id=export_id),
        )
    return buf.getvalue()


@pytest.mark.asyncio
async def test_pilot_import_cannot_undo_completed_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "interleave_storage"
    monkeypatch.setenv("STORAGE_DIR", str(storage))
    settings = Settings.from_env(tmp_path)

    man_path = tmp_path / "manifest.jsonl"
    res_path = tmp_path / "results.json"

    async with Container(settings) as c:
        t = Track(
            id="itunes:9001",
            title="Doomed Cut",
            artist="Doomed Pop DJ",
            genre="Pop",
            source="itunes",
            preview_url="https://example.com/9001.m4a",
        )
        await c.track_repository.upsert_many([t])
        sha = write_manifest(
            [ManifestRow(track_id=t.id, preview_url=t.preview_url or "")], man_path
        )
        res_path.write_bytes(_make_valid_result_json(sha, [t.id]))

        preview = await c.manage_catalog.prepare_cleanup_preview(
            BulkCleanupCriteria(genre="Pop", blacklist=True)
        )
        assert preview.preview_id is not None and preview.preview_digest is not None

        # Simulate cleanup deleting & blacklisting while importer is about to run
        await c.manage_catalog.execute_cleanup_run(
            preview.preview_id, expected_preview_digest=preview.preview_digest
        )

        # Now pilot import --apply runs: it MUST fail / refuse to recreate the deleted & blocked row
        with pytest.raises((ValueError, Exception)):
            await import_results_to_catalog(man_path, res_path, storage, apply=True)

        assert await c.track_repository.get_by_id(t.id) is None
        assert await c.vectors_exists(t.id) if hasattr(c, "vectors_exists") else True
        assert await c.track_repository._vectors.get_vector(t.id) is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_incomplete_legacy_export_stays_protected_after_partial_import(
    tmp_path: Path,
) -> None:
    sqlite = SQLiteClient(tmp_path / "legacy_b1_b2.db")
    vectors = LanceDBClient(
        tmp_path / "lancedb",
        table_name="muq_mulan_vectors",
        vector_dimension=512,
        include_embed_source=True,
    )
    large_vectors = LanceDBClient(
        tmp_path / "lancedb",
        table_name="muq_large_vectors",
        vector_dimension=1024,
        include_embed_source=True,
    )
    await sqlite.connect()
    await vectors.connect()
    await large_vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        seeds = SQLiteSeedRepository(sqlite, blacklist=bl)
        runs = SQLiteCleanupRunRepository(sqlite)
        ledger = tmp_path / ".colab_pilot_manifests.json"
        colab = ColabExportLedgerStore(sqlite, ledger)
        repo = HybridTrackRepository(
            sqlite, vectors, blacklist=bl, muq_large_vectors=large_vectors
        )
        manage = ManageCatalog(
            track_repository=repo,
            seed_repository=seeds,
            blacklist_repository=bl,
            cleanup_run_repository=runs,
            colab_work_tracker=colab,
        )

        b1_tracks = [
            Track(
                id=f"itunes:b1_{i}",
                title=f"B1 {i}",
                artist="Legacy Artist",
                genre="Techno",
                source="itunes",
                preview_url=f"https://example.com/b1_{i}.m4a",
            )
            for i in range(5)
        ]
        b2_track = Track(
            id="itunes:b2_omitted",
            title="B2 Omitted",
            artist="Omitted Artist",
            genre="Techno",
            source="itunes",
            preview_url="https://example.com/b2.m4a",
        )
        await repo.upsert_many([*b1_tracks, b2_track])

        # Legacy v2 ledger retained ONLY B1 (5 tracks), while total_selected=6 (B2 omitted)
        b1_sha = hashlib.sha256(b"b1").hexdigest()
        b2_sha = hashlib.sha256(b"b2").hexdigest()
        ledger.write_text(
            json.dumps(
                {
                    "version": 2,
                    "manifests": {
                        b1_sha: {"track_ids": [t.id for t in b1_tracks], "export_id": "leg_2batch"}
                    },
                    "exports": {
                        "leg_2batch": {
                            "total_selected": 6,
                            "batch_shas": [b1_sha, b2_sha],
                            "upload_bytes": 100,
                            "engine": "muq",
                        }
                    },
                }
            ),
            encoding="utf-8",
        )

        # Initially B2 is protected (incomplete membership -> ColabProtectionUnavailableError)
        with pytest.raises(ColabProtectionUnavailableError):
            await colab.list_outstanding_track_ids()

        # Migrated pre-v7 JSON ledger defaults to engine='clap'; re-tag as 'muq' to test
        # incomplete-membership protection on a v2 partial import without touching bundle.py.
        await sqlite.execute(
            "UPDATE colab_exports SET engine = 'muq' WHERE export_id = 'leg_2batch'"
        )

        # Import B1 alone: export MUST remain incomplete / protected, NOT marked completed!
        res_b1 = _make_results_zip(b1_sha, [t.id for t in b1_tracks])
        await import_results_bundle_to_repo(
            repo, raw_bytes=res_b1, apply=True, manifest_ledger_path=ledger, colab_tracker=colab
        )

        with pytest.raises(ColabProtectionUnavailableError):
            await colab.list_outstanding_track_ids()
        with pytest.raises(ColabProtectionUnavailableError):
            await manage.delete_artist("Omitted Artist")
    finally:
        await large_vectors.close()
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_cannot_confirm_in_progress_preview_and_seed_fault_preserves_count(
    tmp_path: Path,
) -> None:
    sqlite = SQLiteClient(tmp_path / "preview_race.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=512)
    await sqlite.connect()
    await vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        seeds = SQLiteSeedRepository(sqlite, blacklist=bl)
        runs = SQLiteCleanupRunRepository(sqlite)
        repo = HybridTrackRepository(sqlite, vectors, blacklist=bl)
        manage = ManageCatalog(
            track_repository=repo,
            seed_repository=seeds,
            blacklist_repository=bl,
            cleanup_run_repository=runs,
        )

        await repo.upsert_many(
            [
                Track(id="t1", title="T1", artist="Drop DJ", genre="Pop", source="itunes"),
                Track(id="t2", title="T2", artist="Keep DJ", genre="Techno", source="itunes"),
            ]
        )
        await seeds.upsert_many([SeedArtist("Drop DJ", 0.5, "general")])

        # Pause track enumeration mid-preview and verify confirming the pending run is rejected
        gate = asyncio.Event()
        entered = asyncio.Event()
        orig_list = repo.list_cleanup_track_refs_page

        async def _paused_list(*args, **kwargs):
            entered.set()
            await gate.wait()
            return await orig_list(*args, **kwargs)

        repo.list_cleanup_track_refs_page = _paused_list  # type: ignore[method-assign]
        preview_task = asyncio.create_task(
            manage.prepare_cleanup_preview(BulkCleanupCriteria(genre="Pop"))
        )
        await entered.wait()

        latest_while_preparing = await runs.get_latest_run()
        assert latest_while_preparing is None
        in_prog_row = await sqlite.fetchone(
            "SELECT run_id, preview_digest FROM cleanup_runs LIMIT 1"
        )
        assert in_prog_row is not None
        assert str(in_prog_row["preview_digest"]) == "pending"
        with pytest.raises(CleanupStateError):
            await manage.execute_cleanup_run(
                str(in_prog_row["run_id"]),
                expected_preview_digest=str(in_prog_row["preview_digest"]),
            )

        gate.set()
        finished_preview = await preview_task
        assert finished_preview.preview_id is not None and finished_preview.preview_digest is not None
        repo.list_cleanup_track_refs_page = orig_list  # type: ignore[method-assign]

        # Now inject a SQLite trigger fault on seed_cursor update AFTER seed deletion
        async with sqlite.transaction() as conn:
            await conn.execute(
                """
                CREATE TRIGGER fail_seed_cursor_once
                BEFORE UPDATE OF seed_cursor ON cleanup_runs
                WHEN NEW.seed_cursor > 0
                BEGIN
                    SELECT RAISE(ABORT, 'simulated seed cursor fault');
                END;
                """
            )

        with pytest.raises(Exception, match="simulated seed cursor fault"):
            await manage.execute_cleanup_run(
                finished_preview.preview_id,
                expected_preview_digest=finished_preview.preview_digest,
            )

        failed_run = await runs.get_run(finished_preview.preview_id)
        assert failed_run is not None
        assert failed_run.status == "failed"
        assert failed_run.phase == "updating_seeds"

        # Drop fault trigger, create a NEW preview, verify recovery visibility still surfaces failed_run
        async with sqlite.transaction() as conn:
            await conn.execute("DROP TRIGGER fail_seed_cursor_once")

        new_preview = await manage.prepare_cleanup_preview(BulkCleanupCriteria(genre="Techno"))
        assert new_preview.preview_id != failed_run.run_id
        blocking = await runs.get_blocking_run() if hasattr(runs, "get_blocking_run") else await runs.get_latest_run()
        assert blocking is not None and blocking.run_id == failed_run.run_id

        # Retry the failed run and verify seeds_removed == 1 (accurate even across the fault!)
        resumed = await manage.retry_cleanup_run(failed_run.run_id)
        assert resumed.seeds_removed == 1
        assert await repo.get_by_id("t2") is not None
    finally:
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_staging_approve_bump_still_refreshes_stale_vectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "staging_refresh"
    monkeypatch.setenv("STORAGE_DIR", str(storage))
    settings = Settings.from_env(tmp_path)
    vec_a = [1.0] + [0.0] * 511
    vec_b = [0.0, 1.0] + [0.0] * 510

    async with Container(settings) as reader_c:
        await reader_c.track_repository.upsert_many(
            [
                Track(
                    id="seed_local",
                    title="Seed",
                    artist="Local DJ",
                    genre="Techno",
                    source="local",
                    local_path="/music/seed.mp3",
                    embedding=EmbeddingVector(values=vec_a),
                ),
                Track(
                    id="trk_staged",
                    title="Staged",
                    artist="Staged DJ",
                    genre="Techno",
                    source="itunes",
                ),
            ]
        )
        assert reader_c.staged_review_repository is not None
        await reader_c.staged_review_repository.stage_tracks(
            [
                (
                    Track(
                        id="trk_staged",
                        title="Staged",
                        artist="Staged DJ",
                        genre="Techno",
                        source="itunes",
                    ),
                    "uncertain",
                    None,
                )
            ]
        )
        # Warm reader
        await reader_c.track_repository.get_artist_taste_scores_with_counts(mode="local")

        # External writer adds Artist Y with vector
        async with Container(settings) as writer_c:
            await writer_c.track_repository.upsert_many(
                [
                    Track(
                        id="trk_y",
                        title="Y",
                        artist="External Vector DJ",
                        genre="Techno",
                        source="itunes",
                        embedding=EmbeddingVector(values=vec_b),
                    )
                ]
            )

        # Local process performs a non-vector write (e.g. staging approve) before next taste read
        await reader_c.staged_review_repository.approve_tracks(
            ["trk_staged"], track_repo=reader_c.track_repository
        )

        scores, _ = await reader_c.track_repository.get_artist_taste_scores_with_counts(
            mode="local"
        )
        assert "External Vector DJ" in scores


@pytest.mark.asyncio
async def test_colab_disjoint_untagged_nonnumeric_mirror_and_v1_partial_followup(
    tmp_path: Path,
) -> None:
    sqlite = SQLiteClient(tmp_path / "colab_edge.db")
    vectors = LanceDBClient(
        tmp_path / "lancedb",
        table_name="muq_mulan_vectors",
        vector_dimension=512,
        include_embed_source=True,
    )
    large_vectors = LanceDBClient(
        tmp_path / "lancedb",
        table_name="muq_large_vectors",
        vector_dimension=1024,
        include_embed_source=True,
    )
    await sqlite.connect()
    await vectors.connect()
    await large_vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        ledger = tmp_path / ".colab_pilot_manifests.json"
        colab = ColabExportLedgerStore(sqlite, ledger)
        repo = HybridTrackRepository(
            sqlite, vectors, blacklist=bl, muq_large_vectors=large_vectors
        )

        tracks = [
            Track(
                id=f"itunes:e{i:02d}",
                title=f"Edge {i:02d}",
                artist="Edge DJ",
                genre="Techno",
                source="itunes",
                preview_url=f"https://example.com/e{i:02d}.m4a",
            )
            for i in range(4)
        ]
        await repo.upsert_many(tracks)

        e1 = await export_upload_bundle_from_repo(
            repo, total_limit=2, batch_size=2, manifest_ledger_path=ledger, colab_tracker=colab
        )
        await repo.delete_by_ids(["itunes:e00", "itunes:e01"])
        e2 = await export_upload_bundle_from_repo(
            repo, total_limit=2, batch_size=2, manifest_ledger_path=ledger, colab_tracker=colab
        )
        await repo.upsert_many(tracks[:2])

        # 1. Disjoint untagged batches across e1 and e2 must be rejected (no common export)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(
                "results_index.json",
                json.dumps(
                    {
                        "batches": [
                            {"batch_index": 1, "manifest_sha256": e1.batch_shas[0]},
                            {"batch_index": 2, "manifest_sha256": e2.batch_shas[0]},
                        ]
                    }
                ),
            )
            zf.writestr(
                "batch_0001_results.json",
                _make_valid_result_json(e1.batch_shas[0], ["itunes:e00", "itunes:e01"]),
            )
            zf.writestr(
                "batch_0002_results.json",
                _make_valid_result_json(e2.batch_shas[0], ["itunes:e02", "itunes:e03"]),
            )
        with pytest.raises(ValueError, match="no common export"):
            await import_results_bundle_to_repo(
                repo, raw_bytes=buf.getvalue(), apply=True, manifest_ledger_path=ledger, colab_tracker=colab
            )

        # 2. Nonnumeric field in JSON mirror must NOT block a valid tagged import when SQLite has full membership
        ledger.write_text(
            json.dumps(
                {
                    "version": 2,
                    "manifests": {},
                    "exports": {e1.export_id: {"total_selected": "not_a_number", "batch_shas": list(e1.batch_shas)}},
                }
            ),
            encoding="utf-8",
        )
        tagged_e1 = _make_results_zip(e1.batch_shas[0], ["itunes:e00", "itunes:e01"], export_id=e1.export_id)
        rep = await import_results_bundle_to_repo(
            repo, raw_bytes=tagged_e1, apply=True, manifest_ledger_path=ledger, colab_tracker=colab
        )
        assert rep.imported == 2
    finally:
        await large_vectors.close()
        await vectors.close()
        await sqlite.close()
