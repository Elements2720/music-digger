"""CLI and Settings path-isolation tests for ``dig repair-features``."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sqlite3
from pathlib import Path

import lancedb
import pyarrow as pa
import pytest
from typer.testing import CliRunner

from container import Settings
from data.datasources.local.lancedb_client import LanceDBClient
from data.datasources.local.sqlite_client import SQLiteClient
from data.repositories.track_repository import HybridTrackRepository
from domain.entities.track import Track
from domain.value_objects.audio_features import BPM, CamelotKey, EmbeddingVector
from presentation.cli.commands import app


async def _seed_broken_catalog(
    storage_dir: Path,
    *,
    track_id: str = "itunes:1839215369",
    title: str = "Dosa",
    artist: str = "ASHER SWISSA & Ovadia",
    bpm: float = 126.0,
    key: str = "9A",
) -> None:
    sqlite = SQLiteClient(storage_dir / "app.db")
    vectors = LanceDBClient(
        storage_dir / "lancedb",
        table_name="muq_mulan_vectors",
        vector_dimension=512,
        include_embed_source=True,
    )
    await sqlite.connect()
    await vectors.connect()
    try:
        repo = HybridTrackRepository(sqlite, vectors)
        vec = EmbeddingVector(values=tuple(0.01 * ((i % 5) + 1) for i in range(512)))
        await repo.upsert_many(
            [
                Track(
                    id=track_id,
                    title=title,
                    artist=artist,
                    source="itunes",
                    external_id=track_id.replace("itunes:", ""),
                    bpm=BPM(bpm),
                    key=CamelotKey(key),
                    embedding=vec,
                    muq_embed_source="preview",
                )
            ]
        )
        await sqlite.execute(
            "UPDATE tracks SET bpm = NULL, camelot_key = NULL WHERE id = ?",
            (track_id,),
        )
    finally:
        await vectors.close()
        await sqlite.close()


def _create_legacy_unmigrated_catalog(storage_dir: Path) -> None:
    """Create a minimal pre-migration SQLite DB + LanceDB table (no WAL, no migrations)."""
    storage_dir.mkdir(parents=True, exist_ok=True)
    db_path = storage_dir / "app.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE tracks (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                bpm REAL,
                camelot_key TEXT,
                is_embedded INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "INSERT INTO tracks (id, title, artist, bpm, camelot_key, is_embedded) "
            "VALUES ('itunes:legacy1', 'Legacy Track', 'Legacy Artist', NULL, NULL, 1)"
        )
        conn.commit()
    finally:
        conn.close()

    lancedb_dir = storage_dir / "lancedb"
    db = lancedb.connect(str(lancedb_dir))
    schema = pa.schema(
        [
            pa.field("id", pa.string()),
            pa.field("bpm", pa.float32()),
            pa.field("camelot_key", pa.string()),
            pa.field("genre", pa.string()),
            pa.field("vector", pa.list_(pa.float16(), 512)),
        ]
    )
    tbl = db.create_table("muq_mulan_vectors", schema=schema)
    tbl.add(
        [
            {
                "id": "itunes:legacy1",
                "bpm": 125.0,
                "camelot_key": "6A",
                "genre": "Techno",
                "vector": [0.01] * 512,
            }
        ]
    )


def test_settings_from_env_is_stable_and_explicit_storage_dir_beats_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_root = tmp_path / "repo"
    repo_root.mkdir()
    decoy_dir = repo_root / "decoy_storage"
    (repo_root / ".env").write_text(
        "\n".join(
            [
                f"STORAGE_DIR={decoy_dir}",
                f"SQLITE_PATH={decoy_dir / 'decoy.db'}",
                f"LANCEDB_PATH={decoy_dir / 'decoy_lancedb'}",
                f"DOWNLOAD_DIR={decoy_dir / 'decoy_dl'}",
            ]
        ),
        encoding="utf-8",
    )

    sandbox_a = tmp_path / "sandbox_a"
    sandbox_b = tmp_path / "sandbox_b"
    monkeypatch.delenv("SQLITE_PATH", raising=False)
    monkeypatch.delenv("LANCEDB_PATH", raising=False)
    monkeypatch.delenv("DOWNLOAD_DIR", raising=False)
    monkeypatch.setenv("STORAGE_DIR", str(sandbox_a))

    first = Settings.from_env(repo_root)
    second = Settings.from_env(repo_root)

    assert first.storage_dir == sandbox_a.resolve()
    assert first.sqlite_path == (sandbox_a / "app.db").resolve()
    assert first.lancedb_path == (sandbox_a / "lancedb").resolve()
    assert first.download_dir == (sandbox_a / "downloads").resolve()
    assert second == first
    assert "SQLITE_PATH" not in os.environ
    assert "LANCEDB_PATH" not in os.environ

    monkeypatch.setenv("STORAGE_DIR", str(sandbox_b))
    third = Settings.from_env(repo_root)
    assert third.sqlite_path == (sandbox_b / "app.db").resolve()
    assert third.lancedb_path == (sandbox_b / "lancedb").resolve()


def test_cli_repair_features_storage_dir_is_invocation_scoped_and_no_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox_a = tmp_path / "sandbox_a"
    sandbox_b = tmp_path / "sandbox_b"
    asyncio.run(
        _seed_broken_catalog(
            sandbox_a, track_id="itunes:a1", title="Track A", bpm=125.0, key="6A"
        )
    )
    asyncio.run(
        _seed_broken_catalog(
            sandbox_b, track_id="itunes:b1", title="Track B", bpm=128.0, key="8A"
        )
    )

    monkeypatch.setenv("STORAGE_DIR", str(sandbox_b))
    monkeypatch.delenv("SQLITE_PATH", raising=False)
    monkeypatch.delenv("LANCEDB_PATH", raising=False)

    runner = CliRunner()

    # 1. Invoke with --storage-dir sandbox_a (must touch ONLY sandbox_a, and print its paths).
    res_a = runner.invoke(
        app, ["repair-features", "--storage-dir", str(sandbox_a), "--apply"]
    )
    assert res_a.exit_code == 0, res_a.output
    assert str((sandbox_a / "app.db").resolve()) in res_a.output
    assert str((sandbox_a / "lancedb").resolve()) in res_a.output

    # Ensure --storage-dir did not leak into os.environ or affect sandbox_b.
    assert os.environ.get("STORAGE_DIR") == str(sandbox_b)
    assert "SQLITE_PATH" not in os.environ
    assert "LANCEDB_PATH" not in os.environ

    # 2. Second --apply on sandbox_a changes zero rows.
    res_a_second = runner.invoke(
        app, ["repair-features", "--storage-dir", str(sandbox_a), "--apply"]
    )
    assert res_a_second.exit_code == 0, res_a_second.output
    assert re.search(r"Rows scanned\s*│\s*0\b", res_a_second.output)
    assert re.search(r"Rows repaired\s*│\s*0\b", res_a_second.output)

    # 3. Next invocation without --storage-dir must target sandbox_b (still unrepaired).
    res_b_dry = runner.invoke(app, ["repair-features"])
    assert res_b_dry.exit_code == 0, res_b_dry.output
    assert str((sandbox_b / "app.db").resolve()) in res_b_dry.output
    assert str((sandbox_b / "lancedb").resolve()) in res_b_dry.output
    assert re.search(r"Rows repairable\s*│\s*1\b", res_b_dry.output)

    # Confirm sandbox_b is still untouched after dry-run, and sandbox_a was repaired.
    conn_a = sqlite3.connect(sandbox_a / "app.db")
    conn_b = sqlite3.connect(sandbox_b / "app.db")
    try:
        assert conn_a.execute(
            "SELECT bpm, camelot_key FROM tracks WHERE id = 'itunes:a1'"
        ).fetchone() == (125.0, "6A")
        assert conn_b.execute(
            "SELECT bpm, camelot_key FROM tracks WHERE id = 'itunes:b1'"
        ).fetchone() == (None, None)
    finally:
        conn_a.close()
        conn_b.close()


def test_cli_dry_run_is_read_only_without_migration_and_rejects_missing_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy_dir = tmp_path / "legacy_sandbox"
    _create_legacy_unmigrated_catalog(legacy_dir)

    db_file = legacy_dir / "app.db"
    before_sha = hashlib.sha256(db_file.read_bytes()).hexdigest()
    before_files = sorted(p.relative_to(legacy_dir).as_posix() for p in legacy_dir.rglob("*"))

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path / "decoy_env"))
    monkeypatch.delenv("SQLITE_PATH", raising=False)
    monkeypatch.delenv("LANCEDB_PATH", raising=False)

    runner = CliRunner()
    dry_res = runner.invoke(app, ["repair-features", "--storage-dir", str(legacy_dir)])
    assert dry_res.exit_code == 0, dry_res.output
    assert str(db_file.resolve()) in dry_res.output
    assert str((legacy_dir / "lancedb").resolve()) in dry_res.output
    assert re.search(r"Rows repairable\s*│\s*1\b", dry_res.output)

    # Dry-run must not migrate schema, alter DB bytes, or create WAL/extra files.
    assert hashlib.sha256(db_file.read_bytes()).hexdigest() == before_sha
    assert (
        sorted(p.relative_to(legacy_dir).as_posix() for p in legacy_dir.rglob("*"))
        == before_files
    )
    conn = sqlite3.connect(f"file:{db_file.resolve()}?mode=ro", uri=True)
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(tracks)").fetchall()}
        assert "local_path" not in cols
        assert "index_failures" not in cols
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert tables == {"tracks"}
    finally:
        conn.close()

    # Missing / mistyped directory fails clearly and leaves filesystem unchanged.
    missing_dir = tmp_path / "does_not_exist_typo"
    missing_res = runner.invoke(
        app, ["repair-features", "--storage-dir", str(missing_dir)]
    )
    assert missing_res.exit_code != 0
    assert not missing_dir.exists()
    assert str((missing_dir / "app.db").resolve()) in missing_res.output
    assert "Error:" in missing_res.output

    empty_dir = tmp_path / "empty_decoy"
    empty_dir.mkdir()
    empty_res = runner.invoke(app, ["repair-features", "--storage-dir", str(empty_dir)])
    assert empty_res.exit_code != 0
    assert list(empty_dir.iterdir()) == []
    assert "Error:" in empty_res.output

    missing_apply = runner.invoke(
        app, ["repair-features", "--apply", "--storage-dir", str(missing_dir)]
    )
    assert missing_apply.exit_code != 0
    assert not missing_dir.exists()
    assert "Error:" in missing_apply.output


def test_cli_dry_run_handles_hash_in_path_without_sibling_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = tmp_path / "music#1"
    asyncio.run(
        _seed_broken_catalog(
            sandbox, track_id="itunes:hash1", title="Hash Track", bpm=125.0, key="6A"
        )
    )
    db_file = sandbox / "app.db"
    before_sha = hashlib.sha256(db_file.read_bytes()).hexdigest()

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path / "decoy_env"))
    monkeypatch.delenv("SQLITE_PATH", raising=False)
    monkeypatch.delenv("LANCEDB_PATH", raising=False)

    runner = CliRunner()
    res = runner.invoke(app, ["repair-features", "--storage-dir", str(sandbox)])
    assert res.exit_code == 0, res.output
    assert re.search(r"Rows repairable\s*│\s*1\b", res.output)
    assert [p.name for p in tmp_path.iterdir()] == ["music#1"]
    assert hashlib.sha256(db_file.read_bytes()).hexdigest() == before_sha


def test_cli_apply_rejects_unrelated_sqlite_and_empty_lancedb_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unrelated_dir = tmp_path / "unrelated"
    unrelated_dir.mkdir()
    db_path = unrelated_dir / "app.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
        conn.execute("INSERT INTO notes (id, body) VALUES (1, 'keep me')")
        conn.commit()
    finally:
        conn.close()

    lancedb_dir = unrelated_dir / "lancedb"
    lancedb_dir.mkdir()

    before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()

    monkeypatch.setenv("STORAGE_DIR", str(tmp_path / "decoy_env"))
    monkeypatch.delenv("SQLITE_PATH", raising=False)
    monkeypatch.delenv("LANCEDB_PATH", raising=False)

    runner = CliRunner()
    res = runner.invoke(
        app, ["repair-features", "--apply", "--storage-dir", str(unrelated_dir)]
    )
    assert res.exit_code != 0
    assert "Error:" in res.output
    assert list(lancedb_dir.iterdir()) == []
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_sha

    verify_conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        tables = {
            row[0]
            for row in verify_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        assert tables == {"notes"}
        assert verify_conn.execute("SELECT id, body FROM notes").fetchall() == [
            (1, "keep me")
        ]
    finally:
        verify_conn.close()

    # Also verify apply rejects an unrelated app.db even when LanceDB has muq_mulan_vectors.
    lancedb_conn = lancedb.connect(str(lancedb_dir))
    lancedb_conn.create_table(
        "muq_mulan_vectors",
        schema=pa.schema(
            [
                pa.field("id", pa.string()),
                pa.field("bpm", pa.float32()),
                pa.field("camelot_key", pa.string()),
                pa.field("genre", pa.string()),
                pa.field("vector", pa.list_(pa.float16(), 512)),
            ]
        ),
    )
    res_with_lance = runner.invoke(
        app, ["repair-features", "--apply", "--storage-dir", str(unrelated_dir)]
    )
    assert res_with_lance.exit_code != 0
    assert "Error:" in res_with_lance.output
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_sha

