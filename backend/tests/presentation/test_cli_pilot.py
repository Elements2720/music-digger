"""CLI safety, explicit path, decoy .env, and live-storage refusal tests for `dig pilot`."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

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
from data.colab_pilot.storage_guard import live_storage_dir
from data.datasources.local.lancedb_client import (
    MAEST_DIMENSION,
    MUQ_LARGE_DIMENSION,
    MUQ_MULAN_DIMENSION,
    LanceDBClient,
)
from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.track_repository import HybridTrackRepository
from domain.entities.track import Track
from presentation.cli.commands import app


async def _seed_cli_catalog(storage_dir: Path) -> None:
    sqlite = SQLiteClient(storage_dir / "app.db")
    mulan = LanceDBClient(
        storage_dir / "lancedb",
        table_name="muq_mulan_vectors",
        vector_dimension=MUQ_MULAN_DIMENSION,
        include_embed_source=True,
    )
    large = LanceDBClient(
        storage_dir / "lancedb",
        table_name="muq_large_vectors",
        vector_dimension=MUQ_LARGE_DIMENSION,
        include_embed_source=True,
    )
    maest = LanceDBClient(
        storage_dir / "lancedb",
        table_name="maest_vectors",
        vector_dimension=MAEST_DIMENSION,
    )
    await sqlite.connect()
    await mulan.connect()
    await large.connect()
    await maest.connect()
    try:
        repo = HybridTrackRepository(
            sqlite, mulan, maest_vectors=maest, muq_large_vectors=large
        )
        await repo.upsert_many(
            [
                Track(
                    id="itunes:c1",
                    title="CLI Track 1",
                    artist="CLI Artist",
                    source="itunes",
                    external_id="c1",
                    preview_url="https://audio-ssl.itunes.apple.com/c1.m4a",
                ),
                Track(
                    id="itunes:c2",
                    title="CLI Track 2",
                    artist="CLI Artist",
                    source="itunes",
                    external_id="c2",
                    preview_url="https://audio-ssl.itunes.apple.com/c2.m4a",
                ),
            ]
        )
    finally:
        await maest.close()
        await large.close()
        await mulan.close()
        await sqlite.close()


def _make_valid_results(manifest_sha: str, track_ids: list[str]) -> dict[str, object]:
    mulan_vec = [round(1.0 / math.sqrt(512.0), 6)] * 512
    large_vec = [round(1.0 / math.sqrt(1024.0), 6)] * 1024
    return {
        "format_version": MULTI_RESULT_FORMAT_VERSION,
        "engine": "muq",
        "created_at_utc": "2026-12-27T18:00:00Z",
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
        "runtime": {
            "provider": "colab",
            "gpu_name": "NVIDIA L4",
            "cpu_fallback": False,
            "timings": {"processing_seconds": 1.0, "setup_and_model_load_seconds": 2.0},
            "counts": {
                "requested": len(track_ids),
                "succeeded": len(track_ids),
                "failed": 0,
            },
        },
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


def test_cli_pilot_refuses_live_storage_for_all_commands(tmp_path: Path) -> None:
    live = live_storage_dir()
    runner = CliRunner()

    res_export = runner.invoke(
        app,
        [
            "pilot",
            "export",
            "--snapshot-dir",
            str(live),
            "--output",
            str(tmp_path / "m.jsonl"),
        ],
    )
    assert res_export.exit_code != 0
    assert "Refusing live storage" in res_export.output

    res_import = runner.invoke(
        app,
        [
            "pilot",
            "import",
            "--manifest",
            str(tmp_path / "m.jsonl"),
            "--results",
            str(tmp_path / "r.json"),
            "--storage-dir",
            str(live),
        ],
    )
    assert res_import.exit_code != 0
    assert "Refusing live storage" in res_import.output

    res_compare = runner.invoke(
        app,
        [
            "pilot",
            "compare",
            "--manifest",
            str(tmp_path / "m.jsonl"),
            "--results",
            str(tmp_path / "r.json"),
            "--snapshot-dir",
            str(live),
            "--work-dir",
            str(tmp_path / "work"),
        ],
    )
    assert res_compare.exit_code != 0
    assert "Refusing live storage" in res_compare.output


def test_cli_pilot_explicit_temp_target_beats_decoy_env_and_dry_run_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    decoy_dir = tmp_path / "decoy_env_storage"
    asyncio.run(_seed_cli_catalog(decoy_dir))
    decoy_sha = hashlib.sha256((decoy_dir / "app.db").read_bytes()).hexdigest()

    snap_dir = tmp_path / "snap"
    asyncio.run(_seed_cli_catalog(snap_dir))

    target_dir = tmp_path / "target"
    shutil.copytree(snap_dir, target_dir)

    monkeypatch.setenv("STORAGE_DIR", str(decoy_dir))
    monkeypatch.setenv("SQLITE_PATH", str(decoy_dir / "app.db"))
    monkeypatch.setenv("LANCEDB_PATH", str(decoy_dir / "lancedb"))

    runner = CliRunner()
    manifest_path = tmp_path / "cli_manifest.jsonl"

    res_exp = runner.invoke(
        app,
        [
            "pilot",
            "export",
            "--snapshot-dir",
            str(snap_dir),
            "--output",
            str(manifest_path),
            "--limit",
            "2",
        ],
    )
    assert res_exp.exit_code == 0, res_exp.output
    assert str((snap_dir / "app.db").resolve()) in res_exp.output
    assert str(manifest_path.resolve()) in res_exp.output

    manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    results_path = tmp_path / "cli_results.json"
    results_path.write_text(
        json.dumps(_make_valid_results(manifest_sha, ["itunes:c1", "itunes:c2"])),
        encoding="utf-8",
    )

    # Dry-run default writes nothing.
    target_sha_before = hashlib.sha256((target_dir / "app.db").read_bytes()).hexdigest()
    res_dry = runner.invoke(
        app,
        [
            "pilot",
            "import",
            "--manifest",
            str(manifest_path),
            "--results",
            str(results_path),
            "--storage-dir",
            str(target_dir),
        ],
    )
    assert res_dry.exit_code == 0, res_dry.output
    assert "Dry-run" in res_dry.output
    assert str((target_dir / "app.db").resolve()) in res_dry.output
    assert hashlib.sha256((target_dir / "app.db").read_bytes()).hexdigest() == target_sha_before

    # Apply writes ONLY to target_dir, never decoy_dir.
    res_apply = runner.invoke(
        app,
        [
            "pilot",
            "import",
            "--manifest",
            str(manifest_path),
            "--results",
            str(results_path),
            "--storage-dir",
            str(target_dir),
            "--apply",
        ],
    )
    assert res_apply.exit_code == 0, res_apply.output
    assert hashlib.sha256((decoy_dir / "app.db").read_bytes()).hexdigest() == decoy_sha

    # Repeat apply adds zero tracks.
    res_repeat = runner.invoke(
        app,
        [
            "pilot",
            "import",
            "--manifest",
            str(manifest_path),
            "--results",
            str(results_path),
            "--storage-dir",
            str(target_dir),
            "--apply",
        ],
    )
    assert res_repeat.exit_code == 0, res_repeat.output
    assert "Newly committed" in res_repeat.output
    assert "0" in res_repeat.output


def test_cli_pilot_requires_explicit_paths_and_records_timings(tmp_path: Path) -> None:
    import asyncio

    runner = CliRunner()
    for args in (["pilot", "export"], ["pilot", "import"], ["pilot", "compare"]):
        res = runner.invoke(app, args)
        assert res.exit_code != 0

    # `compare --clean` must no longer exist.
    res_clean = runner.invoke(
        app,
        [
            "pilot",
            "compare",
            "--manifest",
            str(tmp_path / "m.jsonl"),
            "--results",
            str(tmp_path / "r.json"),
            "--snapshot-dir",
            str(tmp_path / "s"),
            "--work-dir",
            str(tmp_path / "w"),
            "--clean",
        ],
    )
    assert res_clean.exit_code != 0

    timings_path = tmp_path / "manual_timings.json"
    res_t = runner.invoke(
        app,
        [
            "pilot",
            "record-timings",
            "--output",
            str(timings_path),
            "--colab-elapsed-seconds",
            "95.4",
        ],
    )
    assert res_t.exit_code == 0, res_t.output
    saved = json.loads(timings_path.read_text(encoding="utf-8"))
    assert saved == {"colab_elapsed_seconds": 95.4}

    # record-timings must refuse overwriting an existing file or writing inside a snapshot.
    res_overwrite = runner.invoke(
        app,
        [
            "pilot",
            "record-timings",
            "--output",
            str(timings_path),
            "--colab-elapsed-seconds",
            "10.0",
        ],
    )
    assert res_overwrite.exit_code != 0
    assert json.loads(timings_path.read_text(encoding="utf-8")) == {
        "colab_elapsed_seconds": 95.4
    }

    snap_dir = tmp_path / "snap_guard"
    asyncio.run(_seed_cli_catalog(snap_dir))
    res_in_snap = runner.invoke(
        app,
        [
            "pilot",
            "record-timings",
            "--output",
            str(snap_dir / "timings.json"),
            "--colab-elapsed-seconds",
            "10.0",
        ],
    )
    assert res_in_snap.exit_code != 0
    assert not (snap_dir / "timings.json").exists()

    res_exp_in_snap = runner.invoke(
        app,
        [
            "pilot",
            "export",
            "--snapshot-dir",
            str(snap_dir),
            "--output",
            str(snap_dir / "manifest.jsonl"),
            "--limit",
            "2",
        ],
    )
    assert res_exp_in_snap.exit_code != 0
    assert not (snap_dir / "manifest.jsonl").exists()


def test_cli_pilot_batches_clone_import_verify_search_and_export_failed(
    tmp_path: Path,
) -> None:
    import asyncio

    snap_dir = tmp_path / "snap"
    asyncio.run(_seed_cli_catalog(snap_dir))

    runner = CliRunner()
    batches_dir = tmp_path / "batches"
    res_batches = runner.invoke(
        app,
        [
            "pilot",
            "export-batches",
            "--snapshot-dir",
            str(snap_dir),
            "--output-dir",
            str(batches_dir),
            "--total",
            "2",
            "--batch-size",
            "1",
        ],
    )
    assert res_batches.exit_code == 0, res_batches.output
    assert (batches_dir / "batch_001.jsonl").is_file()
    assert (batches_dir / "batch_002.jsonl").is_file()

    # Clone disposable copy via CLI.
    cloned_dir = tmp_path / "cloned_copy"
    res_clone = runner.invoke(
        app,
        [
            "pilot",
            "clone-snapshot",
            "--snapshot-dir",
            str(snap_dir),
            "--dest-dir",
            str(cloned_dir),
        ],
    )
    assert res_clone.exit_code == 0, res_clone.output

    # Build results where batch 1 succeeds and batch 2 fails.
    sha1 = hashlib.sha256((batches_dir / "batch_001.jsonl").read_bytes()).hexdigest()
    sha2 = hashlib.sha256((batches_dir / "batch_002.jsonl").read_bytes()).hexdigest()
    res1_path = tmp_path / "r1.json"
    res2_path = tmp_path / "r2.json"
    res1_path.write_text(
        json.dumps(_make_valid_results(sha1, ["itunes:c1"])), encoding="utf-8"
    )
    r2_payload = _make_valid_results(sha2, ["itunes:c2"])
    r2_payload["outcomes"] = [
        {"track_id": "itunes:c2", "status": "error", "error": "preview 404"}
    ]
    res2_path.write_text(json.dumps(r2_payload), encoding="utf-8")

    # Import batch 1 with --apply --verify-search and verify transfer metric printed.
    res_imp1 = runner.invoke(
        app,
        [
            "pilot",
            "import",
            "--manifest",
            str(batches_dir / "batch_001.jsonl"),
            "--results",
            str(res1_path),
            "--storage-dir",
            str(cloned_dir),
            "--apply",
            "--verify-search",
        ],
    )
    assert res_imp1.exit_code == 0, res_imp1.output
    assert "Home transfer / 1,000 imported" in res_imp1.output
    assert "Offline Local Search Verification" in res_imp1.output

    # Standalone verify-search works too.
    res_vs = runner.invoke(
        app,
        [
            "pilot",
            "verify-search",
            "--storage-dir",
            str(cloned_dir),
            "--manifest",
            str(batches_dir / "batch_001.jsonl"),
        ],
    )
    assert res_vs.exit_code == 0, res_vs.output
    assert "itunes:c1" in res_vs.output

    # Export failed-only retry manifest.
    retry_out = tmp_path / "retry_c2.jsonl"
    res_retry = runner.invoke(
        app,
        [
            "pilot",
            "export-failed",
            "--manifest",
            str(batches_dir / "batch_001.jsonl"),
            "--manifest",
            str(batches_dir / "batch_002.jsonl"),
            "--results",
            str(res1_path),
            "--results",
            str(res2_path),
            "--output",
            str(retry_out),
        ],
    )
    assert res_retry.exit_code == 0, res_retry.output
    retry_lines = retry_out.read_text(encoding="utf-8").splitlines()
    assert len(retry_lines) == 1
    assert json.loads(retry_lines[0])["track_id"] == "itunes:c2"

    # Live storage refusal on new commands.
    live = live_storage_dir()
    assert (
        runner.invoke(
            app,
            [
                "pilot",
                "export-batches",
                "--snapshot-dir",
                str(live),
                "--output-dir",
                str(tmp_path / "b_live"),
            ],
        ).exit_code
        != 0
    )
    assert (
        runner.invoke(
            app,
            ["pilot", "verify-search", "--storage-dir", str(live)],
        ).exit_code
        != 0
    )
