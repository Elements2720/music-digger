"""Disposable regression tests reproducing every finding in the 2026-11-28 audit."""

from __future__ import annotations

import io
import json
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
from data.repositories.seed_repository import SQLiteSeedRepository
from data.repositories.staged_review_repository import SQLiteStagedReviewRepository
from data.repositories.track_repository import HybridTrackRepository
from data.repositories.write_lock import CrossProcessCatalogWriteLock
from domain.entities.track import Track
from domain.interfaces.repositories import (
    CleanupDriftError,
    CleanupProtectedError,
    ColabProtectionUnavailableError,
)
from domain.use_cases.fetch_artist_tracks import FetchArtistTracks
from domain.use_cases.manage_catalog import BulkCleanupCriteria, ManageCatalog
from domain.value_objects.audio_features import EmbeddingVector


def _vec(idx: int = 0) -> EmbeddingVector:
    arr = [0.0] * 512
    arr[idx % 512] = 1.0
    return EmbeddingVector(values=tuple(arr))


def _make_results_zip(
    manifest_sha: str,
    track_ids: list[str],
    *,
    export_id: str | None = None,
) -> bytes:
    records = []
    mulan_vec = [0.0] * 512
    mulan_vec[0] = 1.0
    large_vec = [0.0] * 1024
    large_vec[0] = 1.0
    for tid in track_ids:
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
    idx_payload: dict[str, object] = {
        "format_version": MULTI_RESULT_FORMAT_VERSION,
        "engine": "muq",
        "batches": [{"batch_file": "batch_0000.json", "manifest_sha256": manifest_sha}],
    }
    if export_id is not None:
        idx_payload["export_id"] = export_id
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("results_index.json", json.dumps(idx_payload))
        zf.writestr("batch_0000.json", json.dumps(batch_payload))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_repro_count_preserving_drift_and_unindexed_to_indexed_drift(
    tmp_path: Path,
) -> None:
    sqlite = SQLiteClient(tmp_path / "drift.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=512)
    await sqlite.connect()
    await vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        liked = SQLiteLikedArtistRepository(sqlite)
        seeds = SQLiteSeedRepository(sqlite, blacklist=bl)
        runs = SQLiteCleanupRunRepository(sqlite)
        repo = HybridTrackRepository(sqlite, vectors, blacklist=bl)
        lock = CrossProcessCatalogWriteLock(sqlite, tmp_path / "catalog.write.lock")
        manage = ManageCatalog(
            track_repository=repo,
            seed_repository=seeds,
            blacklist_repository=bl,
            liked_artist_repository=liked,
            cleanup_run_repository=runs,
            write_lock=lock,
        )

        # Case 1: Count-preserving drift (reassign track t1 to Liked Guy, add t2 for Artist A)
        await liked.like("Liked Guy")
        await repo.upsert_many(
            [Track(id="t1", title="One", artist="Artist A", genre="Pop", source="itunes")]
        )
        p1 = await manage.prepare_cleanup_preview(BulkCleanupCriteria(genre="Pop"))
        assert p1.preview_id is not None and p1.preview_digest is not None

        # Mutate artist of t1 to Liked Guy and insert t2 for Artist A (count stays 1!)
        await sqlite.execute("UPDATE tracks SET artist = 'Liked Guy' WHERE id = 't1'")
        await repo.upsert_many(
            [Track(id="t2", title="Two", artist="Artist A", genre="Pop", source="itunes")]
        )
        with pytest.raises(CleanupDriftError):
            await manage.execute_cleanup_run(
                p1.preview_id, expected_preview_digest=p1.preview_digest
            )
        assert await repo.get_by_id("t1") is not None
        assert await repo.get_by_id("t2") is not None

        # Case 2: Preview unindexed track, then index it before confirm -> must raise CleanupDriftError (no orphan vector!)
        await repo.upsert_many(
            [Track(id="t3", title="Three", artist="Artist B", genre="Rock", source="itunes")]
        )
        p2 = await manage.prepare_cleanup_preview(BulkCleanupCriteria(genre="Rock"))
        assert p2.preview_id is not None and p2.preview_digest is not None
        await repo.upsert_many(
            [
                Track(
                    id="t3",
                    title="Three",
                    artist="Artist B",
                    genre="Rock",
                    source="itunes",
                    embedding=_vec(0),
                )
            ]
        )
        with pytest.raises(CleanupDriftError):
            await manage.execute_cleanup_run(
                p2.preview_id, expected_preview_digest=p2.preview_digest
            )
        assert await repo.get_by_id("t3") is not None
        assert await vectors.count() == 1
    finally:
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_repro_whole_artist_local_protection_and_mixed_year(tmp_path: Path) -> None:
    sqlite = SQLiteClient(tmp_path / "whole.db")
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
                # Mixed iTunes + local-library artist
                Track(id="m1", title="Remote", artist="Mixed Local", genre="Pop", source="itunes"),
                Track(
                    id="m2",
                    title="Local",
                    artist="Mixed Local",
                    genre="Pop",
                    source="local",
                    local_path="C:/music/m2.mp3",
                ),
                # iTunes track with downloaded local_path
                Track(
                    id="d1",
                    title="Downloaded",
                    artist="Downloaded ITunes",
                    genre="Pop",
                    source="itunes",
                    local_path="C:/downloads/d1.m4a",
                ),
                # Dated + undated pair under min_year=2020 with include_unknown_year=False
                Track(
                    id="y1",
                    title="Dated",
                    artist="Mixed Year",
                    genre="Pop",
                    source="itunes",
                    release_year=2022,
                ),
                Track(
                    id="y2",
                    title="Undated",
                    artist="Mixed Year",
                    genre="Pop",
                    source="itunes",
                    release_year=None,
                ),
            ]
        )
        p_src = await manage.prepare_cleanup_preview(
            BulkCleanupCriteria(source="itunes", protect_local=True)
        )
        assert p_src.artist_count == 1
        assert [a.artist for a in p_src.sample_artists] == ["Mixed Year"]

        p_year = await manage.prepare_cleanup_preview(
            BulkCleanupCriteria(min_year=2020, include_unknown_year=False)
        )
        assert p_year.artist_count == 0
    finally:
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_repro_colab_case_variant_delete_and_full_export_disambiguation(
    tmp_path: Path,
) -> None:
    sqlite = SQLiteClient(tmp_path / "colab_repro.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=512)
    await sqlite.connect()
    await vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        seeds = SQLiteSeedRepository(sqlite, blacklist=bl)
        runs = SQLiteCleanupRunRepository(sqlite)
        ledger = tmp_path / ".colab_pilot_manifests.json"
        colab = ColabExportLedgerStore(sqlite, ledger)
        repo = HybridTrackRepository(sqlite, vectors, blacklist=bl)
        manage = ManageCatalog(
            track_repository=repo,
            seed_repository=seeds,
            blacklist_repository=bl,
            cleanup_run_repository=runs,
            colab_work_tracker=colab,
        )

        tracks = [
            Track(
                id=f"itunes:v{i:02d}",
                title=f"Var {i:02d}",
                artist="Case Variant Artist",
                genre="Techno",
                source="itunes",
                preview_url=f"https://audio-ssl.itunes.apple.com/v{i:02d}.m4a",
            )
            for i in range(20)
        ]
        await repo.upsert_many(tracks)

        e1 = await export_upload_bundle_from_repo(
            repo, total_limit=20, batch_size=10, manifest_ledger_path=ledger, colab_tracker=colab
        )
        await repo.delete_by_ids([f"itunes:v{i:02d}" for i in range(10, 20)])
        e2 = await export_upload_bundle_from_repo(
            repo, total_limit=10, batch_size=10, manifest_ledger_path=ledger, colab_tracker=colab
        )
        await repo.upsert_many(tracks[10:])

        # Case variant single delete must be blocked by Colab protection
        with pytest.raises(CleanupProtectedError):
            await manage.delete_artist("case variant artist")

        # Contradictory export_id + upload_bytes (E1 result + E2 upload ZIP) must fail without mutation
        res_e1 = _make_results_zip(e1.batch_shas[0], [f"itunes:v{i:02d}" for i in range(10)], export_id=e1.export_id)
        with pytest.raises(ValueError):
            await import_results_bundle_to_repo(
                repo,
                raw_bytes=res_e1,
                upload_bytes=e2.zip_bytes,
                apply=True,
                manifest_ledger_path=ledger,
                colab_tracker=colab,
            )

        # Discard e2 and re-export identical 10 tracks -> must create a new active hold, NOT reuse discarded
        await colab.discard_export(e1.export_id)
        await colab.discard_export(e2.export_id)
        await repo.delete_by_ids([f"itunes:v{i:02d}" for i in range(10, 20)])
        e3 = await export_upload_bundle_from_repo(
            repo, total_limit=10, batch_size=10, manifest_ledger_path=ledger, colab_tracker=colab
        )
        assert e3.export_id != e2.export_id
        assert "itunes:v00" in await colab.list_outstanding_track_ids()

        # Incomplete legacy membership (total_selected=25, 0 track rows) fails closed
        legacy_inc_db = SQLiteClient(tmp_path / "legacy_incomplete.db")
        await legacy_inc_db.connect()
        try:
            inc_ledger = tmp_path / ".inc_ledger.json"
            inc_ledger.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "manifests": {},
                        "exports": {"leg_25": {"total_selected": 25, "batch_shas": ["sha_missing"]}},
                    }
                ),
                encoding="utf-8",
            )
            inc_store = ColabExportLedgerStore(legacy_inc_db, inc_ledger)
            with pytest.raises(ColabProtectionUnavailableError):
                await inc_store.list_outstanding_track_ids()
        finally:
            await legacy_inc_db.close()

        # Upgraded seed_artists DB keeps PRAGMA foreign_keys = 1 on writer connection
        fk_row = await sqlite.fetchone("PRAGMA foreign_keys")
        assert fk_row is not None and int(fk_row[0]) == 1
    finally:
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_repro_rejected_fetch_must_not_create_fetched_seed(tmp_path: Path) -> None:
    sqlite = SQLiteClient(tmp_path / "fetch_repro.db")
    vectors = LanceDBClient(tmp_path / "lancedb", vector_dimension=512)
    await sqlite.connect()
    await vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        seeds = SQLiteSeedRepository(sqlite, blacklist=bl)
        staged = SQLiteStagedReviewRepository(sqlite)
        repo = HybridTrackRepository(sqlite, vectors, blacklist=bl)

        class _PopProvider:
            async def list_artist_tracks(self, artist: str, *, limit: int = 50):
                return (
                    Track(
                        id="itunes:pop1",
                        title="Pop Cut",
                        artist=artist,
                        genre="Pop",
                        release_year=2023,
                        source="itunes",
                        preview_url="https://example.com/pop.m4a",
                    ),
                )

        uc = FetchArtistTracks(
            catalog_provider=_PopProvider(),  # type: ignore[arg-type]
            track_repository=repo,
            seed_repository=seeds,
            blacklist_repository=bl,
            staged_review_repository=staged,
        )
        res = await uc.execute("Pop Only Artist", electronic_only=True)
        assert res.tracks_saved == 0
        assert await seeds.get_by_name("Pop Only Artist") is None
    finally:
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_partially_known_metadata_and_durable_seeds_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from container import Container, Settings

    sqlite = SQLiteClient(tmp_path / "meta.db")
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

        # Dated + undated pair with include_unknown_year=False must be rejected in BOTH filter and explicit modes
        await repo.upsert_many(
            [
                Track(id="y1", title="Dated", artist="Mixed Year DJ", genre="Pop", release_year=2001, source="itunes"),
                Track(id="y2", title="Undated", artist="Mixed Year DJ", genre="Pop", release_year=None, source="itunes"),
                Track(id="g1", title="Pop Cut", artist="Mixed Genre DJ", genre="Pop", release_year=2001, source="itunes"),
                Track(id="g2", title="Null Genre", artist="Mixed Genre DJ", genre=None, release_year=2001, source="itunes"),
                Track(id="ok1", title="Pure Pop", artist="Pure Pop DJ", genre="Pop", release_year=2001, source="itunes"),
            ]
        )

        # Filter mode: Mixed Year DJ excluded when include_unknown_year=False
        p_year_filter = await manage.prepare_cleanup_preview(
            BulkCleanupCriteria(max_year=2010, include_unknown_year=False)
        )
        assert {a.artist for a in p_year_filter.sample_artists} == {"Mixed Genre DJ", "Pure Pop DJ"}

        # Explicit mode: Mixed Year DJ ALSO excluded when include_unknown_year=False
        p_year_explicit = await manage.prepare_cleanup_preview(
            BulkCleanupCriteria(
                explicit_artists=("Mixed Year DJ", "Pure Pop DJ"),
                max_year=2010,
                include_unknown_year=False,
            )
        )
        assert {a.artist for a in p_year_explicit.sample_artists} == {"Pure Pop DJ"}

        # Genre mode "only" Pop: Mixed Genre DJ (Pop + NULL) must be excluded in both filter & explicit modes
        p_genre_filter = await manage.prepare_cleanup_preview(
            BulkCleanupCriteria(genre="Pop", genre_mode="only")
        )
        assert {a.artist for a in p_genre_filter.sample_artists} == {"Mixed Year DJ", "Pure Pop DJ"}

        p_genre_explicit = await manage.prepare_cleanup_preview(
            BulkCleanupCriteria(
                explicit_artists=("Mixed Genre DJ", "Pure Pop DJ"),
                genre="Pop",
                genre_mode="only",
            )
        )
        assert {a.artist for a in p_genre_explicit.sample_artists} == {"Pure Pop DJ"}

        # Durable seeds_removed count: 0 seeds -> 0 on completion and 0 on replay
        exec_res = await manage.execute_cleanup_run(
            p_genre_explicit.preview_id,  # type: ignore[arg-type]
            expected_preview_digest=p_genre_explicit.preview_digest,
        )
        assert exec_res.seeds_removed == 0
        replay_res = await manage.retry_cleanup_run(p_genre_explicit.preview_id)  # type: ignore[arg-type]
        assert replay_res.seeds_removed == 0
    finally:
        await vectors.close()
        await sqlite.close()

    # Cross-restart preview identity on real Container
    storage = tmp_path / "container_storage"
    monkeypatch.setenv("STORAGE_DIR", str(storage))
    async with Container(Settings.from_env(tmp_path)) as c1:
        await c1.track_repository.upsert_many(
            [Track(id="c1", title="T", artist="Restart DJ", genre="Pop", release_year=2001, source="itunes")]
        )
        p1 = await c1.manage_catalog.prepare_cleanup_preview(BulkCleanupCriteria(genre="Pop"))
    async with Container(Settings.from_env(tmp_path)) as c2:
        p2 = await c2.manage_catalog.prepare_cleanup_preview(BulkCleanupCriteria(genre="Pop"))
    assert p1.preview_id is not None and p2.preview_id is not None
    assert p1.preview_id != p2.preview_id


@pytest.mark.asyncio
async def test_colab_identity_v1_lifecycle_mirror_and_discovery_on_rejection(
    tmp_path: Path,
) -> None:
    import io
    import zipfile

    from domain.entities.track import SeedArtist

    sqlite = SQLiteClient(tmp_path / "colab2.db")
    vectors = LanceDBClient(tmp_path / "lancedb2", vector_dimension=512)
    await sqlite.connect()
    await vectors.connect()
    try:
        bl = SQLiteBlacklistRepository(sqlite)
        seeds = SQLiteSeedRepository(sqlite, blacklist=bl)
        staged = SQLiteStagedReviewRepository(sqlite)
        ledger = tmp_path / ".colab_pilot_manifests.json"
        colab = ColabExportLedgerStore(sqlite, ledger)
        repo = HybridTrackRepository(sqlite, vectors, blacklist=bl)

        tracks = [
            Track(
                id=f"itunes:c{i:02d}",
                title=f"Cut {i:02d}",
                artist="Colab Artist",
                genre="Techno",
                source="itunes",
                preview_url=f"https://audio-ssl.itunes.apple.com/c{i:02d}.m4a",
            )
            for i in range(20)
        ]
        await repo.upsert_many(tracks)

        # 1. First native export + immediate mirror corruption must NOT block SQLite protection
        e1 = await export_upload_bundle_from_repo(
            repo, total_limit=20, batch_size=10, manifest_ledger_path=ledger, colab_tracker=colab
        )
        ledger.write_text("{corrupt json", encoding="utf-8")
        outstanding = await colab.list_outstanding_track_ids()
        assert "itunes:c00" in outstanding

        # 2. Foreign explicit export_id with identical batch_sha must fail and NOT release e1
        foreign_res = _make_results_zip(
            e1.batch_shas[0], [f"itunes:c{i:02d}" for i in range(10)], export_id="foreign_exp_999"
        )
        with pytest.raises(ValueError, match="not found"):
            await import_results_bundle_to_repo(
                repo, raw_bytes=foreign_res, apply=True, manifest_ledger_path=ledger, colab_tracker=colab
            )
        assert "itunes:c00" in await colab.list_outstanding_track_ids()

        # 3. Conflicting export_id between results_index.json and batch payload must fail
        conflict_buf = io.BytesIO()
        with zipfile.ZipFile(conflict_buf, "w") as zf:
            zf.writestr("results_index.json", json.dumps({"export_id": e1.export_id, "batches": []}))
            zf.writestr(
                "batch_0001_results.json",
                json.dumps(
                    {
                        "manifest_sha256": e1.batch_shas[0],
                        "export_id": "other_exp_id",
                        "outcomes": [],
                    }
                ),
            )
        with pytest.raises(ValueError, match="Conflicting export_id"):
            await import_results_bundle_to_repo(
                repo, raw_bytes=conflict_buf.getvalue(), apply=True, manifest_ledger_path=ledger, colab_tracker=colab
            )

        # 4. Partially retained v2 legacy export (total_selected=20, only 10 in manifests) fails closed
        part_db = SQLiteClient(tmp_path / "part_legacy.db")
        await part_db.connect()
        try:
            part_ledger = tmp_path / ".part_ledger.json"
            part_ledger.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "manifests": {"sha_1": {"track_ids": [f"t{i}" for i in range(10)], "export_id": "exp_part"}},
                        "exports": {"exp_part": {"total_selected": 20, "batch_shas": ["sha_1", "sha_2"]}},
                    }
                ),
                encoding="utf-8",
            )
            part_store = ColabExportLedgerStore(part_db, part_ledger)
            with pytest.raises(ColabProtectionUnavailableError):
                await part_store.list_outstanding_track_ids()
        finally:
            await part_db.close()

        # 5. Missing 'manifests' in v2 ledger must not fall through to v1
        bad_v2_db = SQLiteClient(tmp_path / "bad_v2.db")
        await bad_v2_db.connect()
        try:
            bad_v2_ledger = tmp_path / ".bad_v2.json"
            bad_v2_ledger.write_text(json.dumps({"version": 2, "exports": {}}), encoding="utf-8")
            bad_v2_store = ColabExportLedgerStore(bad_v2_db, bad_v2_ledger)
            with pytest.raises(ColabProtectionUnavailableError):
                await bad_v2_store.list_outstanding_track_ids()
        finally:
            await bad_v2_db.close()

        # 6. discover_related=True must NOT record related seeds on all-Pop rejection
        class _MixedProvider:
            async def list_artist_tracks(self, artist: str, *, limit: int = 50):
                genre = "Pop" if artist == "Pop Rejected" else "Techno"
                return (
                    Track(
                        id=f"itunes:{artist}",
                        title="Cut",
                        artist=artist,
                        genre=genre,
                        release_year=2023,
                        source="itunes",
                        preview_url="https://example.com/a.m4a",
                    ),
                )

        class _DiscoveryStub:
            async def list_related_artists(self, artist_name: str, limit: int = 10):
                return (SeedArtist("Related DJ", 0.8, "electronic"),)

            async def discover(self, **kwargs):
                return [SeedArtist("Related DJ", 0.8, "electronic")]

        uc = FetchArtistTracks(
            catalog_provider=_MixedProvider(),  # type: ignore[arg-type]
            track_repository=repo,
            seed_repository=seeds,
            seed_discovery=_DiscoveryStub(),  # type: ignore[arg-type]
            blacklist_repository=bl,
            staged_review_repository=staged,
        )
        rej = await uc.execute("Pop Rejected", electronic_only=True, discover_related=True)
        assert rej.tracks_saved == 0
        assert rej.related_seeds_found == 0
        assert await seeds.get_by_name("Related DJ") is None

        acc = await uc.execute("Techno Accepted", electronic_only=True, discover_related=True)
        assert acc.tracks_saved == 1
        assert acc.related_seeds_found == 1
        assert await seeds.get_by_name("Related DJ") is not None
    finally:
        await vectors.close()
        await sqlite.close()


@pytest.mark.asyncio
async def test_stale_vector_reader_refreshes_and_pilot_import_respects_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from container import Container, Settings
    from data.colab_pilot.importer import import_results_to_catalog
    from data.colab_pilot.manifest import ManifestRow, write_manifest
    from domain.entities.track import EmbeddingVector
    from domain.interfaces.repositories import CatalogWriteBusyError

    storage = tmp_path / "vec_refresh"
    monkeypatch.setenv("STORAGE_DIR", str(storage))
    settings = Settings.from_env(tmp_path)
    monkeypatch.delenv("STORAGE_DIR", raising=False)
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
                    id="trk_x",
                    title="X",
                    artist="Artist X",
                    genre="Techno",
                    source="itunes",
                    embedding=EmbeddingVector(values=vec_a),
                ),
            ]
        )
        scores_before, _ = await reader_c.track_repository.get_artist_taste_scores_with_counts(
            mode="local"
        )
        assert scores_before["Artist X"][0] > 99.0
        assert "Artist Y" not in scores_before

        async with Container(settings) as writer_c:
            await writer_c.track_repository.upsert_many(
                [
                    Track(
                        id="trk_x",
                        title="X",
                        artist="Artist X",
                        genre="Techno",
                        source="itunes",
                        embedding=EmbeddingVector(values=vec_b),
                    ),
                    Track(
                        id="trk_y",
                        title="Y",
                        artist="Artist Y",
                        genre="Techno",
                        source="itunes",
                        embedding=EmbeddingVector(values=vec_b),
                    ),
                ]
            )

        scores_after, _ = await reader_c.track_repository.get_artist_taste_scores_with_counts(
            mode="local"
        )
        assert scores_after["Artist X"][0] < 1.0
        assert "Artist Y" in scores_after and scores_after["Artist Y"][0] < 1.0

        await reader_c.track_repository.upsert_many(
            [
                Track(
                    id="trk_q",
                    title="Queued",
                    artist="Queued DJ",
                    genre="Techno",
                    source="itunes",
                    preview_url="https://example.com/q.m4a",
                )
            ]
        )
        man_path = tmp_path / "m.jsonl"
        res_path = tmp_path / "r.json"
        sha = write_manifest(
            [ManifestRow(track_id="trk_q", preview_url="https://example.com/q.m4a")],
            man_path,
        )
        res_path.write_text(
            json.dumps(
                {
                    "format_version": MULTI_RESULT_FORMAT_VERSION,
                    "engine": "muq",
                    "manifest_sha256": sha,
                    "manifest_track_count": 1,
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
                            "track_id": "trk_q",
                            "status": "ok",
                            "muq_mulan_embedding": vec_a,
                            "muq_large_embedding": [1.0] + [0.0] * 1023,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        assert reader_c.catalog_write_lock is not None
        async with reader_c.catalog_write_lock.acquire("external_holder"):
            with pytest.raises(CatalogWriteBusyError):
                await import_results_to_catalog(
                    man_path, res_path, storage, apply=True
                )
