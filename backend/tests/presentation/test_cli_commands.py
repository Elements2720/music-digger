"""CLI regression tests for Wave 2C (no os.environ mutation, exit codes, query counts, locks)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from api_fakes import make_container
from typer.testing import CliRunner

from domain.entities.track import BlacklistEntry, SeedArtist
from presentation.cli.commands import app as cli_app


def _patch_cli_container(
    monkeypatch: pytest.MonkeyPatch,
    fake_container: Any,
    captured_settings: list[Any] | None = None,
) -> list[str]:
    import presentation.cli.curation_commands as curation_mod
    import presentation.cli.pipeline_commands as pipeline_mod

    lock_ops: list[str] = []

    class _SpyLock:
        def acquire(self, op: str, **_kwargs: Any) -> Any:
            class _Ctx:
                async def __aenter__(self_inner) -> None:
                    lock_ops.append(op)

                async def __aexit__(self_inner, *exc: object) -> None:
                    return None

            return _Ctx()

    fake_container.catalog_write_lock = _SpyLock()

    class _ContainerWrapper:
        def __init__(self, settings: Any = None) -> None:
            if captured_settings is not None:
                captured_settings.append(settings)
            if settings is not None:
                fake_container.settings = settings

        async def __aenter__(self) -> Any:
            return fake_container

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(pipeline_mod, "Container", _ContainerWrapper)
    monkeypatch.setattr(curation_mod, "Container", _ContainerWrapper)
    return lock_ops


def test_dig_index_turbo_and_selective_flags_never_mutate_os_environ(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = make_container()
    exec_calls: list[dict[str, Any]] = []

    async def _fake_execute(**kwargs: Any) -> Any:
        exec_calls.append(kwargs)
        return SimpleNamespace(
            processed=1,
            failed=0,
            embedded_total=1,
            tracks_per_minute=60.0,
            elapsed_seconds=1.0,
            cold_start_seconds=0.1,
            input_wait_seconds=0.1,
            embed_call_seconds=0.5,
            persist_seconds=0.1,
            effective_cpu_workers=10,
            effective_decode_workers=24,
            oom_retries=0,
            cpu_fallbacks=0,
        )

    fake.index_catalog.execute = _fake_execute
    captured_settings: list[Any] = []
    lock_ops = _patch_cli_container(monkeypatch, fake, captured_settings)

    for key in (
        "ANALYSIS_MAX_WORKERS",
        "MUQ_MULAN_BATCH_SIZE",
        "INDEX_TRACK_BATCH_SIZE",
        "PREVIEW_CONCURRENCY",
        "INDEX_QUEUE_MAXSIZE",
    ):
        monkeypatch.delenv(key, raising=False)

    env_before = dict(os.environ)
    runner = CliRunner()
    res = runner.invoke(
        cli_app,
        [
            "index",
            "--turbo",
            "--workers",
            "10",
            "--artists",
            "Solomun, ARTBAT",
            "--liked-only",
            "--prioritize-liked",
        ],
    )
    assert res.exit_code == 0, res.output
    assert dict(os.environ) == env_before
    assert captured_settings and captured_settings[0] is not None
    assert captured_settings[0].cpu_workers == 10
    assert captured_settings[0].preview_concurrency == 24
    assert captured_settings[0].track_batch_size == 32
    assert exec_calls[-1]["artists"] == ("Solomun", "ARTBAT")
    assert exec_calls[-1]["liked_only"] is True
    assert exec_calls[-1]["prioritize_liked"] is True
    assert "index" in lock_ops


def test_dig_like_artist_exits_1_when_blacklisted_and_blacklist_list_filters_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    fake = make_container()
    asyncio.run(
        fake.blacklist_repository.add(
            BlacklistEntry(
                id=None,
                kind="artist",
                normalized_key="spamdj",
                display_name="SpamDJ",
                artist_name="SpamDJ",
            )
        )
    )
    asyncio.run(
        fake.blacklist_repository.add(
            BlacklistEntry(
                id=None,
                kind="artist",
                normalized_key="cleanother",
                display_name="CleanOther",
                artist_name="CleanOther",
            )
        )
    )
    _patch_cli_container(monkeypatch, fake)
    runner = CliRunner()

    like_res = runner.invoke(cli_app, ["like-artist", "SpamDJ"])
    assert like_res.exit_code == 1
    assert "blacklisted" in like_res.output.lower()

    bl_res = runner.invoke(cli_app, ["blacklist-list", "-q", "Spam"])
    assert bl_res.exit_code == 0, bl_res.output
    assert "(1 total)" in bl_res.output


def test_dig_seeds_purge_malformed_and_consistent_write_locks_and_pilot_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = make_container()
    fake.seed_repository.seeds.append(
        SeedArtist("Bad [Bracket]", 0.9, "electronic", status="pending", source="user")
    )
    lock_ops = _patch_cli_container(monkeypatch, fake)
    runner = CliRunner()

    # Incompatible --malformed + --source rejected cleanly
    bad_combo = runner.invoke(
        cli_app, ["seeds-purge", "--malformed", "--source", "deezer", "--force"]
    )
    assert bad_combo.exit_code == 1

    # Valid --malformed purge
    ok_purge = runner.invoke(cli_app, ["seeds-purge", "--malformed", "--force"])
    assert ok_purge.exit_code == 0, ok_purge.output
    assert all(s.name != "Bad [Bracket]" for s in fake.seed_repository.seeds)

    # seed-crawl, seed-llm, download acquire catalog_write_lock
    lock_ops.clear()
    assert (
        runner.invoke(
            cli_app, ["seed-crawl", "--electronic-limit", "5", "--general-limit", "0"]
        ).exit_code
        == 0
    )
    assert "seed_crawl" in lock_ops

    lock_ops.clear()
    assert (
        runner.invoke(
            cli_app, ["seed-llm", "--genre", "Techno", "--count", "5"]
        ).exit_code
        == 0
    )
    assert "seed_llm" in lock_ops

    lock_ops.clear()
    assert runner.invoke(cli_app, ["download", "itunes:1"]).exit_code == 0
    assert "download_track" in lock_ops

    # dig pilot async runtime error prints Error: and exits 1 without raw exception leak
    snap_dir = tmp_path / "missing_snap"
    snap_dir.mkdir()
    pilot_res = runner.invoke(
        cli_app,
        [
            "pilot",
            "export",
            "--snapshot-dir",
            str(snap_dir),
            "--output",
            str(tmp_path / "out.jsonl"),
        ],
    )
    assert pilot_res.exit_code == 1
    assert "Error:" in pilot_res.output


def test_dig_analyze_set_acquires_catalog_write_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = make_container()
    fake.set_downloader.apply_cookie_overrides = lambda **_kw: None
    lock_ops = _patch_cli_container(monkeypatch, fake)
    runner = CliRunner()

    res = runner.invoke(
        cli_app,
        ["analyze-set", "https://youtube.test/watch?v=1"],
    )
    assert res.exit_code == 0, res.output
    assert "analyze_set" in lock_ops


def test_dig_index_track_ids_option_forwards_and_validates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = make_container()
    exec_calls: list[dict[str, Any]] = []

    async def _fake_execute(**kwargs: Any) -> Any:
        exec_calls.append(kwargs)
        return SimpleNamespace(
            processed=2,
            failed=0,
            embedded_total=2,
            tracks_per_minute=60.0,
            elapsed_seconds=1.0,
            cold_start_seconds=0.1,
            input_wait_seconds=0.1,
            embed_call_seconds=0.5,
            persist_seconds=0.1,
            effective_cpu_workers=6,
            effective_decode_workers=2,
            oom_retries=0,
            cpu_fallbacks=0,
        )

    fake.index_catalog.execute = _fake_execute
    _patch_cli_container(monkeypatch, fake)
    runner = CliRunner()

    ok_res = runner.invoke(
        cli_app,
        ["index", "--track-ids", "t1,t2", "--reindex"],
    )
    assert ok_res.exit_code == 0, ok_res.output
    assert exec_calls[-1]["track_ids"] == ("t1", "t2")
    assert exec_calls[-1]["reindex"] is True

    bad_res = runner.invoke(cli_app, ["index", "--track-ids", "  "])
    assert bad_res.exit_code != 0
    assert "--track-ids" in bad_res.output


def test_dig_stats_and_seed_crawl_and_fetch_cli_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import presentation.cli.commands as cmds_mod

    fake = make_container()
    fake.seed_repository.seeds.append(
        SeedArtist("Review DJ", 0.5, "electronic", status="review_only", source="itunes-snowball")
    )
    fake.seed_repository.seeds.append(
        SeedArtist("Empty DJ", 0.5, "electronic", status="filtered_empty", source="deezer")
    )
    dashboard_calls = 0
    orig_counts = fake.seed_repository.get_dashboard_counts

    async def _spy_counts() -> dict[str, int]:
        nonlocal dashboard_calls
        dashboard_calls += 1
        return await orig_counts()

    fake.seed_repository.get_dashboard_counts = _spy_counts

    class _ContainerWrapper:
        def __init__(self, settings: Any = None) -> None:
            del settings

        async def __aenter__(self) -> Any:
            return fake

        async def __aexit__(self, *exc: object) -> None:
            return None

    monkeypatch.setattr(cmds_mod, "Container", _ContainerWrapper)
    _patch_cli_container(monkeypatch, fake)

    runner = CliRunner()
    stats_res = runner.invoke(cli_app, ["stats"])
    assert stats_res.exit_code == 0, stats_res.output
    assert dashboard_calls == 1
    assert "trusted pending" in stats_res.output.lower()
    assert "snowball" in stats_res.output.lower()
    assert "review_only" in stats_res.output
    assert "filtered_empty" in stats_res.output

    # dig seed-crawl prints New pending and Already known
    async def _seed_exec(**kwargs: Any) -> Any:
        del kwargs
        return SimpleNamespace(
            discovered=10,
            llm_generated=0,
            written=10,
            electronic_total=20,
            general_total=5,
            new_pending=4,
            already_known=6,
        )

    fake.build_seed_list.execute = _seed_exec
    sc_res = runner.invoke(cli_app, ["seed-crawl", "--electronic-limit", "10", "--general-limit", "0"])
    assert sc_res.exit_code == 0, sc_res.output
    assert "New pending" in sc_res.output and "4" in sc_res.output
    assert "Already known" in sc_res.output and "6" in sc_res.output

    # dig fetch-metadata new flags & output rows
    fm_calls: list[dict[str, Any]] = []

    async def _fm_exec(**kwargs: Any) -> Any:
        fm_calls.append(kwargs)
        return SimpleNamespace(
            artists_processed=2,
            artists_failed=0,
            artists_skipped=1,
            tracks_found=15,
            tracks_saved=8,
            tracks_staged=3,
            tracks_indexed=5,
            rate_limited=True,
        )

    fake.fetch_catalog_metadata.execute = _fm_exec
    fm_res = runner.invoke(
        cli_app,
        [
            "fetch-metadata",
            "--include-untrusted",
            "--retry-filtered",
            "--auto-index",
            "--no-strict-review-broad-electronic",
            "--allowed-genres",
            "Techno, House",
        ],
    )
    assert fm_res.exit_code == 0, fm_res.output
    assert fm_calls[-1]["trusted_seeds_only"] is False
    assert fm_calls[-1]["retry_filtered"] is True
    assert fm_calls[-1]["auto_index"] is True
    assert fm_calls[-1]["strict_review_broad_electronic"] is False
    assert fm_calls[-1]["allowed_genres"] == ("Techno", "House")
    assert "Tracks staged" in fm_res.output
    assert "Artists skipped" in fm_res.output
    assert "Tracks indexed" in fm_res.output
    assert "Rate limited" in fm_res.output

    # dig seed-itunes new flags & output rows
    si_calls: list[dict[str, Any]] = []

    async def _si_exec(**kwargs: Any) -> Any:
        si_calls.append(kwargs)
        return SimpleNamespace(
            terms_processed=1,
            terms_failed=0,
            tracks_found=10,
            tracks_saved=4,
            tracks_staged=2,
            artists_discovered=3,
            rate_limited=True,
        )

    fake.crawl_itunes_seeds.execute = _si_exec
    si_res = runner.invoke(
        cli_app,
        [
            "seed-itunes",
            "--terms",
            "techno",
            "--no-strict-review-broad-electronic",
            "--allowed-genres",
            "Techno, Minimal",
        ],
    )
    assert si_res.exit_code == 0, si_res.output
    assert si_calls[-1]["strict_review_broad_electronic"] is False
    assert si_calls[-1]["allowed_genres"] == ("Techno", "Minimal")
    assert "Tracks staged" in si_res.output
    assert "Rate limited" in si_res.output

    # dig index new flags & global --reindex preview_index_queue
    idx_preview_calls: list[dict[str, Any]] = []
    idx_exec_calls: list[dict[str, Any]] = []
    orig_preview = fake.track_repository.preview_index_queue

    async def _spy_prev(**kwargs: Any) -> Any:
        idx_preview_calls.append(kwargs)
        return await orig_preview(**kwargs)

    async def _idx_exec(**kwargs: Any) -> Any:
        idx_exec_calls.append(kwargs)
        return SimpleNamespace(
            processed=0,
            failed=0,
            embedded_total=0,
            tracks_per_minute=0.0,
            elapsed_seconds=0.1,
            cold_start_seconds=0.0,
            input_wait_seconds=0.0,
            embed_call_seconds=0.0,
            persist_seconds=0.0,
            effective_cpu_workers=6,
            effective_decode_workers=16,
            oom_retries=0,
            cpu_fallbacks=0,
        )

    fake.track_repository.preview_index_queue = _spy_prev
    fake.index_catalog.execute = _idx_exec
    idx_res = runner.invoke(
        cli_app,
        [
            "index",
            "--reindex",
            "--min-year",
            "2020",
            "--no-allow-missing-genre",
            "--allowed-genres",
            "Techno, House",
        ],
    )
    assert idx_res.exit_code == 0, idx_res.output
    assert idx_preview_calls[-1]["reindex"] is True
    assert idx_preview_calls[-1]["min_year"] == 2020
    assert idx_preview_calls[-1]["allow_missing_genre"] is False
    assert idx_preview_calls[-1]["allowed_genres"] == ("Techno", "House")
    assert idx_exec_calls[-1]["min_year"] == 2020
    assert idx_exec_calls[-1]["allow_missing_genre"] is False
    assert idx_exec_calls[-1]["allowed_genres"] == ("Techno", "House")


def test_dig_index_maest_backfill_reset_engine_and_pilot_export_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import presentation.cli.pilot_commands as pilot_mod

    fake = make_container()
    pending_calls: list[int] = []
    exec_calls: list[dict[str, Any]] = []
    outstanding_engines: list[str | None] = []

    async def _maest_pending(*, max_failures: int = 3) -> int:
        pending_calls.append(max_failures)
        return 9

    async def _fake_execute(**kwargs: Any) -> Any:
        exec_calls.append(kwargs)
        return SimpleNamespace(
            processed=9,
            failed=0,
            embedded_total=9,
            tracks_per_minute=180.0,
            elapsed_seconds=3.0,
            cold_start_seconds=0.1,
            input_wait_seconds=0.2,
            embed_call_seconds=2.0,
            persist_seconds=0.2,
            effective_cpu_workers=6,
            effective_decode_workers=16,
            oom_retries=0,
            cpu_fallbacks=0,
        )

    async def _spy_outstanding(*, engines: Any = None) -> frozenset[str]:
        outstanding_engines.append(engines)
        return frozenset()

    fake.track_repository.count_maest_pending = _maest_pending  # type: ignore[method-assign]
    fake.index_catalog.execute = _fake_execute
    fake.colab_work_tracker.list_outstanding_track_ids = _spy_outstanding  # type: ignore[method-assign]
    _patch_cli_container(monkeypatch, fake)

    runner = CliRunner()

    # Incompatible flag combo rejected before running
    bad_idx = runner.invoke(cli_app, ["index", "--maest-backfill", "--liked-only"])
    assert bad_idx.exit_code != 0
    bad_reindex = runner.invoke(cli_app, ["index", "--maest-backfill", "--reindex"])
    assert bad_reindex.exit_code != 0
    bad_muq_reindex = runner.invoke(cli_app, ["index", "--muq-backfill", "--reindex"])
    assert bad_muq_reindex.exit_code != 0
    bad_both = runner.invoke(cli_app, ["index", "--muq-backfill", "--maest-backfill"])
    assert bad_both.exit_code != 0

    # Valid --maest-backfill
    ok_idx = runner.invoke(cli_app, ["index", "--maest-backfill", "--limit", "0"])
    assert ok_idx.exit_code == 0, ok_idx.output
    assert pending_calls == [3]
    assert exec_calls[-1]["maest_backfill_only"] is True

    # Valid --muq-backfill with --batch-size auto coerced cleanly + --track-ids allowed
    muq_idx = runner.invoke(
        cli_app,
        ["index", "--muq-backfill", "--batch-size", "auto", "--track-ids", "itunes:1"],
    )
    assert muq_idx.exit_code == 0, muq_idx.output
    assert exec_calls[-1]["muq_backfill_only"] is True
    assert exec_calls[-1]["track_ids"] == ("itunes:1",)

    # reset-embeddings engine checks & overlap with "all"
    orig_t1 = fake.track_repository.tracks["itunes:1"]
    seeded_both = orig_t1.__class__(
        **{
            **{f: getattr(orig_t1, f) for f in orig_t1.__dataclass_fields__},
            "maest_embedded": True,
        }
    )
    fake.track_repository.tracks["itunes:1"] = seeded_both
    rst_muq = runner.invoke(cli_app, ["reset-embeddings", "--engine", "muq", "--force"])
    assert rst_muq.exit_code == 0, rst_muq.output
    assert outstanding_engines[-1] == ("muq", "all")

    fake.track_repository.tracks["itunes:1"] = seeded_both
    rst_maest = runner.invoke(cli_app, ["reset-embeddings", "--engine", "maest", "--force"])
    assert rst_maest.exit_code == 0, rst_maest.output
    assert outstanding_engines[-1] == ("maest", "all")

    fake.track_repository.tracks["itunes:1"] = seeded_both
    rst_res = runner.invoke(cli_app, ["reset-embeddings", "--force"])
    assert rst_res.exit_code == 0, rst_res.output
    assert outstanding_engines[-1] is None

    # pilot export --engine maest forwards engine="maest"
    snap_dir = tmp_path / "snap"
    snap_dir.mkdir()
    out_path = tmp_path / "manifest.jsonl"
    export_kwargs: list[dict[str, Any]] = []

    async def _fake_export_manifest(**kwargs: Any) -> Any:
        export_kwargs.append(kwargs)
        return SimpleNamespace(
            selected_count=3,
            scanned_candidates=3,
            skipped_non_public_url=0,
            manifest_sha256="abc123",
        )

    monkeypatch.setattr(
        pilot_mod.Container,
        "pilot_resolve_storage",
        staticmethod(lambda p: (snap_dir, snap_dir / "app.db", snap_dir / "lancedb")),
    )
    monkeypatch.setattr(
        pilot_mod.Container,
        "pilot_refuse_protected_output",
        staticmethod(lambda p, **_kw: out_path),
    )
    monkeypatch.setattr(
        pilot_mod.Container,
        "pilot_export_manifest",
        staticmethod(_fake_export_manifest),
    )

    exp_res = runner.invoke(
        cli_app,
        [
            "pilot",
            "export",
            "--snapshot-dir",
            str(snap_dir),
            "--output",
            str(out_path),
            "--engine",
            "maest",
        ],
    )
    assert exp_res.exit_code == 0, exp_res.output
    assert export_kwargs[-1]["engine"] == "maest"


def test_dig_purge_legacy_clap_vectors_dry_run_and_apply(tmp_path: Path) -> None:
    import lancedb
    import pyarrow as pa

    storage_dir = tmp_path / "purge_test"
    lancedb_dir = storage_dir / "lancedb"
    lancedb_dir.mkdir(parents=True)
    db_path = storage_dir / "app.db"
    import sqlite3

    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE tracks (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()

    db = lancedb.connect(str(lancedb_dir))
    db.create_table(
        "track_vectors",
        schema=pa.schema([pa.field("id", pa.string()), pa.field("vector", pa.list_(pa.float16(), 512))]),
    ).add([{"id": "legacy:1", "vector": [0.01] * 512}])
    db.create_table(
        "set_vectors",
        schema=pa.schema([pa.field("id", pa.string()), pa.field("vector", pa.list_(pa.float16(), 512))]),
    ).add([{"id": "set:1", "vector": [0.01] * 512}])

    runner = CliRunner()
    dry = runner.invoke(cli_app, ["purge-legacy-clap-vectors", "--storage-dir", str(storage_dir)])
    assert dry.exit_code == 0, dry.output
    assert (lancedb_dir / "track_vectors.lance").exists()
    assert (lancedb_dir / "set_vectors.lance").exists()
    assert "dry-run" in dry.output.lower()

    applied = runner.invoke(
        cli_app,
        ["purge-legacy-clap-vectors", "--storage-dir", str(storage_dir), "--apply"],
    )
    assert applied.exit_code == 0, applied.output
    assert not (lancedb_dir / "track_vectors.lance").exists()
    assert not (lancedb_dir / "set_vectors.lance").exists()


def test_dig_purge_legacy_clap_vectors_handles_lock_and_os_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import presentation.cli.pipeline_commands as pipeline_mod
    from domain.interfaces.repositories import (
        CatalogWriteBusyError,
        DirtyCleanupRecoveryError,
    )

    runner = CliRunner()
    for exc, expected in [
        (CatalogWriteBusyError("catalog write lock held"), "Catalog is busy"),
        (DirtyCleanupRecoveryError("run-42"), "run-42"),
        (OSError("file in use"), "file in use"),
    ]:
        async def _fail(*_a: Any, _exc: BaseException = exc, **_kw: Any) -> Any:
            raise _exc

        monkeypatch.setattr(
            pipeline_mod.Container,
            "purge_legacy_clap_vectors",
            staticmethod(_fail),
        )
        res = runner.invoke(
            cli_app,
            ["purge-legacy-clap-vectors", "--storage-dir", str(tmp_path), "--apply"],
        )
        assert res.exit_code == 1
        assert expected in res.output


def test_dig_reset_embeddings_muq_counts_union_of_half_embedded_tracks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = make_container()
    t1 = fake.track_repository.tracks["itunes:1"]
    t2 = t1.__class__(
        **{
            **{f: getattr(t1, f) for f in t1.__dataclass_fields__},
            "id": "itunes:2",
            "title": "Large Only",
            "muq_mulan_embedded": False,
            "muq_large_embedded": True,
        }
    )
    fake.track_repository.tracks["itunes:1"] = t1.__class__(
        **{
            **{f: getattr(t1, f) for f in t1.__dataclass_fields__},
            "muq_mulan_embedded": True,
            "muq_large_embedded": False,
        }
    )
    fake.track_repository.tracks["itunes:2"] = t2
    _patch_cli_container(monkeypatch, fake)

    runner = CliRunner()
    res = runner.invoke(
        cli_app,
        ["reset-embeddings", "--engine", "muq"],
        input="n\n",
    )
    assert res.exit_code == 1  # aborted by user declining confirmation
    assert "Delete 2 stored muq embedding(s)?" in res.output




