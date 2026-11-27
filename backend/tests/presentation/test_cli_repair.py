"""CLI tests for ``dig repair-features``."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from data.datasources.local.lancedb_client import LanceDBClient
from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.track_repository import HybridTrackRepository
from domain.entities.track import Track
from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector
from presentation.cli.commands import app


async def _seed_broken_catalog(storage_dir: Path) -> None:
    sqlite = SQLiteClient(storage_dir / "app.db")
    vectors = LanceDBClient(storage_dir / "lancedb", vector_dimension=512)
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        vec = EmbeddingVector(values=tuple(0.01 * ((i % 5) + 1) for i in range(512)))
        await repo.upsert_many(
            [
                Track(
                    id="itunes:1839215369",
                    title="Dosa",
                    artist="ASHER SWISSA & Ovadia",
                    source="itunes",
                    external_id="1839215369",
                    bpm=BPM(126.0),
                    key=CamelotKey("9A"),
                    embedding=vec,
                )
            ]
        )
        await sqlite.execute(
            "UPDATE tracks SET bpm = NULL, camelot_key = NULL WHERE id = 'itunes:1839215369'"
        )
    finally:
        await vectors.close()
        await sqlite.close()


def test_cli_repair_features_defaults_to_dry_run_and_applies_with_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage_dir = tmp_path / "storage"
    asyncio.run(_seed_broken_catalog(storage_dir))

    monkeypatch.setenv("STORAGE_DIR", str(storage_dir))
    monkeypatch.setenv("SQLITE_PATH", str(storage_dir / "app.db"))
    monkeypatch.setenv("LANCEDB_PATH", str(storage_dir / "lancedb"))
    monkeypatch.setenv("SET_CACHE_DIR", str(storage_dir / "cache"))
    monkeypatch.setenv("DOWNLOAD_DIR", str(storage_dir / "downloads"))
    monkeypatch.setenv("PLAYWRIGHT_STORAGE_DIR", str(storage_dir / "playwright_amdl"))

    runner = CliRunner()

    dry_res = runner.invoke(app, ["repair-features"])
    assert dry_res.exit_code == 0, dry_res.output
    assert "dry-run" in dry_res.output
    assert "Rows repairable" in dry_res.output
    assert "Dry-run only" in dry_res.output

    async def read_row() -> tuple[float | None, str | None]:
        sqlite = SQLiteClient(storage_dir / "app.db")
        await sqlite.connect()
        try:
            row = await sqlite.fetchone(
                "SELECT bpm, camelot_key FROM tracks WHERE id = 'itunes:1839215369'"
            )
            assert row is not None
            return (row["bpm"], row["camelot_key"])
        finally:
            await sqlite.close()

    assert asyncio.run(read_row()) == (None, None)

    apply_res = runner.invoke(
        app, ["repair-features", "--apply", "--storage-dir", str(storage_dir)]
    )
    assert apply_res.exit_code == 0, apply_res.output
    assert "apply" in apply_res.output
    assert "Rows repaired" in apply_res.output
    assert asyncio.run(read_row()) == (126.0, "9A")

    second_res = runner.invoke(app, ["repair-features", "--apply"])
    assert second_res.exit_code == 0, second_res.output
    assert "Rows scanned" in second_res.output
    # Second apply sees 0 scanned / 0 repaired rows.
    assert re.search(r"Rows scanned\s*│\s*0\b", second_res.output)
    assert re.search(r"Rows repaired\s*│\s*0\b", second_res.output)
