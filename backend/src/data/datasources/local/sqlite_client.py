"""Async SQLite connection and schema management.

The database is a single local file (``storage/app.db`` by default). WAL mode
lets the CLI and a future API process read while a metadata batch is writing,
without ever loading the catalog into memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

from domain._validation import normalize_artist_key, normalize_track_key

LOGGER = logging.getLogger(__name__)
SCHEMA_USER_VERSION = 7
_LIGATURE_CHARS = frozenset("øØłŁæÆœŒđĐðÐþÞßẞ")

SCHEMA = """
CREATE TABLE IF NOT EXISTS seed_artists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    name_normalized TEXT NOT NULL UNIQUE,
    deezer_id TEXT,
    priority_score REAL NOT NULL DEFAULT 0.0
        CHECK (priority_score >= 0.0 AND priority_score <= 1.0),
    category TEXT NOT NULL
        CHECK (category IN ('electronic', 'general')),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'fetched', 'failed', 'filtered_empty', 'review_only')),
    source TEXT NOT NULL DEFAULT 'unknown',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_seed_artists_deezer_id
    ON seed_artists(deezer_id) WHERE deezer_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_seed_artists_status_priority
    ON seed_artists(status, priority_score DESC);
CREATE INDEX IF NOT EXISTS idx_seed_artists_source_priority
    ON seed_artists(LOWER(source), priority_score DESC, name COLLATE NOCASE ASC);
CREATE INDEX IF NOT EXISTS idx_seed_artists_status_source_priority
    ON seed_artists(status, LOWER(source), priority_score DESC, name COLLATE NOCASE ASC);

CREATE TABLE IF NOT EXISTS tracks (
    id TEXT PRIMARY KEY,
    itunes_track_id TEXT UNIQUE,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    normalized_key TEXT NOT NULL UNIQUE,
    album TEXT,
    genre TEXT,
    duration_sec REAL,
    release_year INTEGER,
    preview_url TEXT,
    artwork_url TEXT,
    store_url TEXT,
    bpm REAL,
    camelot_key TEXT,
    is_embedded INTEGER NOT NULL DEFAULT 0
        CHECK (is_embedded IN (0, 1)),
    is_heard INTEGER NOT NULL DEFAULT 0
        CHECK (is_heard IN (0, 1)),
    index_failures INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'itunes',
    external_id TEXT,
    isrc TEXT,
    local_path TEXT,
    embed_source TEXT
        CHECK (embed_source IS NULL OR embed_source IN ('preview', 'local_core', 'local_segment')),
    maest_embedded INTEGER NOT NULL DEFAULT 0
        CHECK (maest_embedded IN (0, 1)),
    style_tags TEXT,
    muq_mulan_embedded INTEGER NOT NULL DEFAULT 0
        CHECK (muq_mulan_embedded IN (0, 1)),
    muq_large_embedded INTEGER NOT NULL DEFAULT 0
        CHECK (muq_large_embedded IN (0, 1)),
    muq_embed_source TEXT
        CHECK (muq_embed_source IS NULL OR muq_embed_source IN ('preview', 'local_core', 'local_segment')),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_tracks_external_id
    ON tracks(source, external_id);
CREATE INDEX IF NOT EXISTS idx_tracks_bpm ON tracks(bpm);
CREATE INDEX IF NOT EXISTS idx_tracks_genre ON tracks(genre);
CREATE INDEX IF NOT EXISTS idx_tracks_heard ON tracks(is_heard);

-- Composite indexes (additive, ML-REFACTOR): cover the dashboard and
-- artist-summary aggregates so they stay index-only scans. They only
-- reference the tracks table (defined above), never a later table.
CREATE INDEX IF NOT EXISTS idx_tracks_embedded_artist
    ON tracks(is_embedded, artist);
CREATE INDEX IF NOT EXISTS idx_tracks_embedded_bpm
    ON tracks(is_embedded, bpm);
CREATE INDEX IF NOT EXISTS idx_tracks_embedded_camelot
    ON tracks(is_embedded, camelot_key);
CREATE INDEX IF NOT EXISTS idx_tracks_embedded_genre
    ON tracks(is_embedded, genre);

-- Phase 1 scaling indexes: fast artist grouping/artwork, recent embedded
-- ordering without temp B-tree sorts, analytics scans, and queue lookup.
CREATE INDEX IF NOT EXISTS idx_tracks_artist
    ON tracks(artist);
CREATE INDEX IF NOT EXISTS idx_tracks_artist_art
    ON tracks(artist, updated_at DESC) WHERE artwork_url IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tracks_embedded_recent
    ON tracks(
        is_embedded,
        CASE WHEN bpm IS NULL OR bpm = '' THEN 1 ELSE 0 END,
        updated_at DESC,
        id DESC
    );
CREATE INDEX IF NOT EXISTS idx_tracks_embedded_updated
    ON tracks(is_embedded, updated_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_tracks_camelot_nonempty
    ON tracks(camelot_key) WHERE camelot_key IS NOT NULL AND TRIM(camelot_key) != '';
CREATE INDEX IF NOT EXISTS idx_tracks_genre_nonempty
    ON tracks(genre, is_embedded) WHERE genre IS NOT NULL AND TRIM(genre) != '';
CREATE INDEX IF NOT EXISTS idx_tracks_unembedded_queue
    ON tracks(is_embedded, created_at, id) WHERE preview_url IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tracks_reindex_queue
    ON tracks(created_at, id) WHERE preview_url IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tracks_local_upgrade
    ON tracks(created_at, id) WHERE local_path IS NOT NULL AND TRIM(local_path) != '';
CREATE INDEX IF NOT EXISTS idx_tracks_maest_pending ON tracks(maest_embedded, index_failures, created_at, id);
CREATE INDEX IF NOT EXISTS idx_tracks_muq_pending ON tracks(muq_mulan_embedded, muq_large_embedded, index_failures, created_at, id);

CREATE TABLE IF NOT EXISTS dj_sets (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source_url TEXT,
    duration_sec REAL,
    artist TEXT,
    thumbnail_url TEXT,
    bpm_min REAL,
    bpm_max REAL,
    embedding_model TEXT NOT NULL DEFAULT 'clap',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS set_passages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    set_id TEXT NOT NULL REFERENCES dj_sets(id) ON DELETE CASCADE,
    start_sec REAL NOT NULL,
    end_sec REAL NOT NULL,
    bpm REAL,
    camelot_key TEXT,
    exact_id_match INTEGER NOT NULL DEFAULT 0
        CHECK (exact_id_match IN (0, 1)),
    exact_id_title TEXT,
    exact_id_artist TEXT,
    exact_id_source TEXT,
    embedding BLOB,
    closest_matches_json TEXT NOT NULL DEFAULT '[]',
    UNIQUE (set_id, start_sec, end_sec)
);

CREATE INDEX IF NOT EXISTS idx_set_passages_set_id
    ON set_passages(set_id, start_sec);

CREATE TABLE IF NOT EXISTS blacklist (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL
        CHECK (kind IN ('artist', 'track')),
    normalized_key TEXT NOT NULL,
    display_name TEXT NOT NULL,
    artist_name TEXT,
    track_title TEXT,
    reason TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(kind, normalized_key)
);

CREATE INDEX IF NOT EXISTS idx_blacklist_kind
    ON blacklist(kind);
CREATE INDEX IF NOT EXISTS idx_blacklist_normalized_key
    ON blacklist(normalized_key);

CREATE TABLE IF NOT EXISTS liked_artists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    artist_name TEXT NOT NULL,
    normalized_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_liked_artists_key
    ON liked_artists(normalized_key);

CREATE TABLE IF NOT EXISTS liked_tracks (
    track_id TEXT PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_liked_tracks_created
    ON liked_tracks(created_at DESC, track_id);

CREATE TABLE IF NOT EXISTS planned_sets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS planned_set_tracks (
    set_id INTEGER NOT NULL REFERENCES planned_sets(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    PRIMARY KEY(set_id, position)
);

CREATE INDEX IF NOT EXISTS idx_planned_set_tracks_set_id
    ON planned_set_tracks(set_id);

CREATE TABLE IF NOT EXISTS staged_review_tracks (
    id TEXT PRIMARY KEY,
    external_id TEXT,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT,
    genre TEXT,
    release_year INTEGER,
    duration_sec REAL,
    preview_url TEXT,
    artwork_url TEXT,
    store_url TEXT,
    isrc TEXT,
    source TEXT NOT NULL DEFAULT 'itunes',
    seed_name TEXT,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_staged_review_reason
    ON staged_review_tracks(reason, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_staged_review_artist
    ON staged_review_tracks(artist);

CREATE TABLE IF NOT EXISTS colab_exports (
    export_id TEXT PRIMARY KEY,
    status TEXT NOT NULL
        CHECK (status IN ('active', 'partial', 'completed', 'discarded', 'legacy_unattributed')),
    total_selected INTEGER NOT NULL,
    upload_bytes INTEGER NOT NULL DEFAULT 0,
    batch_shas_json TEXT NOT NULL,
    source_format TEXT NOT NULL DEFAULT 'v2_zip',
    engine TEXT NOT NULL DEFAULT 'clap',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS colab_export_batches (
    export_id TEXT NOT NULL REFERENCES colab_exports(export_id) ON DELETE CASCADE,
    batch_index INTEGER NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    track_count INTEGER NOT NULL,
    PRIMARY KEY (export_id, manifest_sha256)
);

CREATE INDEX IF NOT EXISTS idx_colab_export_batches_sha
    ON colab_export_batches(manifest_sha256);

CREATE TABLE IF NOT EXISTS colab_export_tracks (
    export_id TEXT NOT NULL REFERENCES colab_exports(export_id) ON DELETE CASCADE,
    manifest_sha256 TEXT NOT NULL,
    track_id TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT 'pending',
    PRIMARY KEY (export_id, track_id)
);

CREATE INDEX IF NOT EXISTS idx_colab_export_tracks_track_id
    ON colab_export_tracks(track_id);

CREATE TABLE IF NOT EXISTS cleanup_runs (
    run_id TEXT PRIMARY KEY,
    preview_digest TEXT NOT NULL,
    criteria_json TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('previewed', 'running', 'failed', 'completed')),
    phase TEXT NOT NULL
        CHECK (phase IN ('previewed', 'deleting_vectors', 'deleting_tracks', 'updating_seeds', 'completed')),
    blacklist_artists INTEGER NOT NULL DEFAULT 1,
    reason TEXT,
    total_tracks INTEGER NOT NULL,
    total_artists INTEGER NOT NULL,
    vector_cursor INTEGER NOT NULL DEFAULT 0,
    track_cursor INTEGER NOT NULL DEFAULT 0,
    seed_cursor INTEGER NOT NULL DEFAULT 0,
    tracks_deleted_count INTEGER NOT NULL DEFAULT 0,
    artists_deleted_count INTEGER NOT NULL DEFAULT 0,
    artists_blacklisted_count INTEGER NOT NULL DEFAULT 0,
    blocks_withheld_count INTEGER NOT NULL DEFAULT 0,
    seeds_removed_count INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS cleanup_run_tracks (
    run_id TEXT NOT NULL REFERENCES cleanup_runs(run_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    track_id TEXT NOT NULL,
    artist TEXT NOT NULL,
    is_embedded INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_cleanup_run_tracks_run_artist
    ON cleanup_run_tracks(run_id, artist);

CREATE TABLE IF NOT EXISTS artist_mbid_cache (
    normalized_key TEXT PRIMARY KEY,
    artist_name TEXT NOT NULL,
    mbid TEXT,
    resolved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS catalog_write_locks (
    lock_name TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    pid INTEGER NOT NULL,
    acquired_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    heartbeat_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS cache_revisions (
    scope TEXT PRIMARY KEY,
    revision INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TRIGGER IF NOT EXISTS trg_blacklist_rev_ins AFTER INSERT ON blacklist
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('blacklist', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;
CREATE TRIGGER IF NOT EXISTS trg_blacklist_rev_upd AFTER UPDATE ON blacklist
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('blacklist', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;
CREATE TRIGGER IF NOT EXISTS trg_blacklist_rev_del AFTER DELETE ON blacklist
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('blacklist', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;

CREATE TRIGGER IF NOT EXISTS trg_liked_artists_rev_ins AFTER INSERT ON liked_artists
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('liked_artists', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;
CREATE TRIGGER IF NOT EXISTS trg_liked_artists_rev_upd AFTER UPDATE ON liked_artists
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('liked_artists', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;
CREATE TRIGGER IF NOT EXISTS trg_liked_artists_rev_del AFTER DELETE ON liked_artists
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('liked_artists', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;

CREATE TRIGGER IF NOT EXISTS trg_liked_tracks_rev_ins AFTER INSERT ON liked_tracks
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('liked_tracks', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;
CREATE TRIGGER IF NOT EXISTS trg_liked_tracks_rev_upd AFTER UPDATE ON liked_tracks
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('liked_tracks', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;
CREATE TRIGGER IF NOT EXISTS trg_liked_tracks_rev_del AFTER DELETE ON liked_tracks
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('liked_tracks', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;

CREATE VIRTUAL TABLE IF NOT EXISTS tracks_fts USING fts5(
    title,
    artist,
    content='tracks',
    content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS trg_tracks_fts_ins AFTER INSERT ON tracks
BEGIN
    INSERT INTO tracks_fts(rowid, title, artist)
    VALUES (new.rowid, new.title, new.artist);
END;
CREATE TRIGGER IF NOT EXISTS trg_tracks_fts_del AFTER DELETE ON tracks
BEGIN
    INSERT INTO tracks_fts(tracks_fts, rowid, title, artist)
    VALUES ('delete', old.rowid, old.title, old.artist);
END;
CREATE TRIGGER IF NOT EXISTS trg_tracks_fts_upd AFTER UPDATE OF title, artist ON tracks
BEGIN
    INSERT INTO tracks_fts(tracks_fts, rowid, title, artist)
    VALUES ('delete', old.rowid, old.title, old.artist);
    INSERT INTO tracks_fts(rowid, title, artist)
    VALUES (new.rowid, new.title, new.artist);
END;

CREATE TRIGGER IF NOT EXISTS trg_planned_sets_rev_ins AFTER INSERT ON planned_set_tracks
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('planned_sets', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;
CREATE TRIGGER IF NOT EXISTS trg_planned_sets_rev_del AFTER DELETE ON planned_set_tracks
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('planned_sets', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;

CREATE TRIGGER IF NOT EXISTS trg_tracks_rev_ins AFTER INSERT ON tracks
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('catalog', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;
CREATE TRIGGER IF NOT EXISTS trg_tracks_rev_upd AFTER UPDATE ON tracks
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('catalog', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;
CREATE TRIGGER IF NOT EXISTS trg_tracks_rev_del AFTER DELETE ON tracks
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('catalog', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
END;

"""


_TRACK_COLUMN_MIGRATIONS: tuple[tuple[str, str], ...] = (
    # (column, DDL) — columns referenced by SCHEMA indexes or Phase 3 code
    # that pre-Phase-2/3 databases may lack. NOT NULL requires a DEFAULT.
    ("source", "TEXT NOT NULL DEFAULT 'itunes'"),
    ("external_id", "TEXT"),
    ("index_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("local_path", "TEXT"),
)

# Phase 4 set-analysis columns for databases created before Phase 4.
_DJ_SET_COLUMN_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("artist", "TEXT"),
    ("thumbnail_url", "TEXT"),
    ("bpm_min", "REAL"),
    ("bpm_max", "REAL"),
)

_SET_PASSAGE_COLUMN_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("exact_id_title", "TEXT"),
    ("exact_id_artist", "TEXT"),
    ("exact_id_source", "TEXT"),
    ("embedding", "BLOB"),
)

_CLEANUP_RUN_COLUMN_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("seeds_removed_count", "INTEGER NOT NULL DEFAULT 0"),
)


def _has_ligature_char(*values: Any) -> bool:
    for val in values:
        if isinstance(val, str) and any(ch in _LIGATURE_CHARS for ch in val):
            return True
    return False


async def _has_composite_unique_index(
    connection: aiosqlite.Connection,
    table: str,
    expected_columns: tuple[str, ...],
) -> bool:
    async with connection.execute(f"PRAGMA index_list({table})") as cursor:
        idx_rows = await cursor.fetchall()
    for idx in idx_rows:
        is_unique = bool(idx[2])
        if not is_unique:
            continue
        idx_name = str(idx[1])
        async with connection.execute(f"PRAGMA index_info({idx_name})") as info_cur:
            cols = tuple(str(r[2]) for r in await info_cur.fetchall())
        if cols == expected_columns:
            return True
    return False


async def _renormalize_ligature_keys(connection: aiosqlite.Connection) -> None:
    """Re-normalize legacy rows containing Nordic/Latin non-NFKD ligatures."""
    # 1. tracks.normalized_key
    async with connection.execute(
        "SELECT id, artist, title, normalized_key, is_embedded, is_heard, local_path FROM tracks"
    ) as cursor:
        track_rows = await cursor.fetchall()
    for row in track_rows:
        row_id = str(row["id"])
        artist = str(row["artist"])
        title = str(row["title"])
        old_key = str(row["normalized_key"])
        if not _has_ligature_char(old_key, artist, title):
            continue
        new_key = normalize_track_key(artist, title)
        if new_key == old_key:
            continue
        async with connection.execute(
            "SELECT id, is_embedded, is_heard, local_path FROM tracks WHERE normalized_key = ?",
            (new_key,),
        ) as dup_cur:
            conflict = await dup_cur.fetchone()
        if conflict is None:
            await connection.execute(
                "UPDATE tracks SET normalized_key = ? WHERE id = ?",
                (new_key, row_id),
            )
        elif str(conflict["id"]) != row_id:
            keeper_id = str(conflict["id"])
            if bool(row["is_embedded"]) and not bool(conflict["is_embedded"]):
                merged_heard = max(int(row["is_heard"] or 0), int(conflict["is_heard"] or 0))
                merged_local = row["local_path"] or conflict["local_path"]
                await connection.execute("DELETE FROM tracks WHERE id = ?", (keeper_id,))
                await connection.execute(
                    "UPDATE tracks SET normalized_key = ?, is_heard = ?, local_path = ? WHERE id = ?",
                    (new_key, merged_heard, merged_local, row_id),
                )
            else:
                merged_heard = max(int(row["is_heard"] or 0), int(conflict["is_heard"] or 0))
                merged_local = conflict["local_path"] or row["local_path"]
                await connection.execute(
                    "UPDATE tracks SET is_heard = ?, local_path = ? WHERE id = ?",
                    (merged_heard, merged_local, keeper_id),
                )
                await connection.execute("DELETE FROM tracks WHERE id = ?", (row_id,))

    # 2. blacklist.normalized_key
    async with connection.execute(
        "SELECT id, kind, normalized_key, display_name, artist_name, track_title FROM blacklist"
    ) as cursor:
        bl_rows = await cursor.fetchall()
    for row in bl_rows:
        bl_id = int(row["id"])
        kind = str(row["kind"])
        old_key = str(row["normalized_key"])
        artist_name = row["artist_name"]
        track_title = row["track_title"]
        display_name = str(row["display_name"])
        if not _has_ligature_char(old_key, artist_name, track_title, display_name):
            continue
        if kind == "track":
            if artist_name and track_title:
                new_key = normalize_track_key(str(artist_name), str(track_title))
            elif "|" in old_key:
                part_a, part_t = old_key.split("|", 1)
                new_key = f"{normalize_artist_key(part_a)}|{normalize_artist_key(part_t)}"
            else:
                new_key = normalize_artist_key(old_key)
        else:
            new_key = normalize_artist_key(str(artist_name or display_name or old_key))
        if not new_key or new_key == old_key:
            continue
        async with connection.execute(
            "SELECT id FROM blacklist WHERE kind = ? AND normalized_key = ?",
            (kind, new_key),
        ) as dup_cur:
            conflict = await dup_cur.fetchone()
        if conflict is None:
            await connection.execute(
                "UPDATE blacklist SET normalized_key = ? WHERE id = ?",
                (new_key, bl_id),
            )
        elif int(conflict["id"]) != bl_id:
            await connection.execute("DELETE FROM blacklist WHERE id = ?", (bl_id,))

    # 3. liked_artists.normalized_key
    async with connection.execute(
        "SELECT id, artist_name, normalized_key FROM liked_artists"
    ) as cursor:
        liked_rows = await cursor.fetchall()
    for row in liked_rows:
        liked_id = int(row["id"])
        artist_name = str(row["artist_name"])
        old_key = str(row["normalized_key"])
        if not _has_ligature_char(old_key, artist_name):
            continue
        new_key = normalize_artist_key(artist_name or old_key)
        if not new_key or new_key == old_key:
            continue
        async with connection.execute(
            "SELECT id FROM liked_artists WHERE normalized_key = ?",
            (new_key,),
        ) as dup_cur:
            conflict = await dup_cur.fetchone()
        if conflict is None:
            await connection.execute(
                "UPDATE liked_artists SET normalized_key = ? WHERE id = ?",
                (new_key, liked_id),
            )
        elif int(conflict["id"]) != liked_id:
            await connection.execute("DELETE FROM liked_artists WHERE id = ?", (liked_id,))

    # 4. seed_artists.name_normalized
    async with connection.execute(
        "SELECT id, name, name_normalized, deezer_id, priority_score, category, status FROM seed_artists"
    ) as cursor:
        seed_rows = await cursor.fetchall()
    for row in seed_rows:
        seed_id = int(row["id"])
        name = str(row["name"])
        old_key = str(row["name_normalized"])
        if not _has_ligature_char(old_key, name):
            continue
        new_key = normalize_artist_key(name or old_key)
        if not new_key or new_key == old_key:
            continue
        async with connection.execute(
            "SELECT id, deezer_id, priority_score, category, status FROM seed_artists WHERE name_normalized = ?",
            (new_key,),
        ) as dup_cur:
            conflict = await dup_cur.fetchone()
        if conflict is None:
            await connection.execute(
                "UPDATE seed_artists SET name_normalized = ? WHERE id = ?",
                (new_key, seed_id),
            )
        elif int(conflict["id"]) != seed_id:
            keeper_id = int(conflict["id"])
            merged_prio = max(float(conflict["priority_score"] or 0.0), float(row["priority_score"] or 0.0))
            merged_deezer = conflict["deezer_id"] or row["deezer_id"]
            merged_cat = (
                "electronic"
                if (conflict["category"] == "electronic" or row["category"] == "electronic")
                else str(conflict["category"])
            )
            merged_status = (
                "fetched"
                if (conflict["status"] == "fetched" or row["status"] == "fetched")
                else str(conflict["status"])
            )
            await connection.execute("DELETE FROM seed_artists WHERE id = ?", (seed_id,))
            await connection.execute(
                """
                UPDATE seed_artists
                SET priority_score = ?, deezer_id = ?, category = ?, status = ?, updated_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (merged_prio, merged_deezer, merged_cat, merged_status, keeper_id),
            )


async def _migrate(connection: aiosqlite.Connection) -> None:
    """Apply ordered PRAGMA user_version migrations and ensure full schema."""
    async with connection.execute("PRAGMA table_info(tracks)") as cursor:
        tracks_columns = {str(row[1]) for row in await cursor.fetchall()}
    tracks_altered = False
    if tracks_columns and "embed_source" not in tracks_columns:
        await connection.execute("ALTER TABLE tracks ADD COLUMN embed_source TEXT")
        tracks_altered = True
    if tracks_columns and "maest_embedded" not in tracks_columns:
        await connection.execute(
            "ALTER TABLE tracks ADD COLUMN maest_embedded INTEGER NOT NULL DEFAULT 0 "
            "CHECK (maest_embedded IN (0, 1))"
        )
        tracks_altered = True
    if tracks_columns and "style_tags" not in tracks_columns:
        await connection.execute("ALTER TABLE tracks ADD COLUMN style_tags TEXT")
        tracks_altered = True
    if tracks_columns and "muq_mulan_embedded" not in tracks_columns:
        await connection.execute(
            "ALTER TABLE tracks ADD COLUMN muq_mulan_embedded INTEGER NOT NULL DEFAULT 0 "
            "CHECK (muq_mulan_embedded IN (0, 1))"
        )
        tracks_altered = True
    if tracks_columns and "muq_large_embedded" not in tracks_columns:
        await connection.execute(
            "ALTER TABLE tracks ADD COLUMN muq_large_embedded INTEGER NOT NULL DEFAULT 0 "
            "CHECK (muq_large_embedded IN (0, 1))"
        )
        tracks_altered = True
    if tracks_columns and "muq_embed_source" not in tracks_columns:
        await connection.execute(
            "ALTER TABLE tracks ADD COLUMN muq_embed_source TEXT "
            "CHECK (muq_embed_source IS NULL OR muq_embed_source IN ('preview', 'local_core', 'local_segment'))"
        )
        tracks_altered = True
    if tracks_altered and connection.in_transaction:
        await connection.commit()

    async with connection.execute("PRAGMA table_info(dj_sets)") as ds_cursor:
        dj_sets_columns = {str(row[1]) for row in await ds_cursor.fetchall()}
    if dj_sets_columns and "embedding_model" not in dj_sets_columns:
        await connection.execute(
            "ALTER TABLE dj_sets ADD COLUMN embedding_model TEXT NOT NULL DEFAULT 'clap'"
        )
        if connection.in_transaction:
            await connection.commit()

    async with connection.execute("PRAGMA table_info(colab_exports)") as ce_cursor:
        ce_columns = {str(row[1]) for row in await ce_cursor.fetchall()}
    if ce_columns and "engine" not in ce_columns:
        await connection.execute(
            "ALTER TABLE colab_exports ADD COLUMN engine TEXT NOT NULL DEFAULT 'clap'"
        )
        if connection.in_transaction:
            await connection.commit()

    async with connection.execute("PRAGMA user_version") as ver_cursor:
        ver_row = await ver_cursor.fetchone()
    user_version = int(ver_row[0]) if ver_row is not None else 0

    if user_version < 1:
        migrations: dict[str, tuple[tuple[str, str], ...]] = {
            "tracks": _TRACK_COLUMN_MIGRATIONS,
            "dj_sets": _DJ_SET_COLUMN_MIGRATIONS,
            "set_passages": _SET_PASSAGE_COLUMN_MIGRATIONS,
            "cleanup_runs": _CLEANUP_RUN_COLUMN_MIGRATIONS,
        }
        for table, columns in migrations.items():
            async with connection.execute(f"PRAGMA table_info({table})") as cursor:
                existing = {str(row[1]) for row in await cursor.fetchall()}
            if not existing:
                continue
            for name, ddl in columns:
                if name not in existing:
                    await connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"
                    )

        if connection.in_transaction:
            await connection.commit()

        # Rebuild pre-existing legacy blacklist table if composite UNIQUE(kind, normalized_key) is absent
        async with connection.execute("PRAGMA table_info(blacklist)") as bl_cur:
            has_blacklist = bool(await bl_cur.fetchall())
        if has_blacklist and not await _has_composite_unique_index(
            connection, "blacklist", ("kind", "normalized_key")
        ):
            if connection.in_transaction:
                await connection.commit()
            await connection.execute("PRAGMA foreign_keys = OFF")
            await connection.execute(
                """
                CREATE TABLE blacklist_migrated (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL CHECK (kind IN ('artist', 'track')),
                    normalized_key TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    artist_name TEXT,
                    track_title TEXT,
                    reason TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(kind, normalized_key)
                )
                """
            )
            await connection.execute(
                """
                INSERT OR IGNORE INTO blacklist_migrated (
                    id, kind, normalized_key, display_name, artist_name, track_title, reason, created_at
                )
                SELECT id, kind, normalized_key, display_name, artist_name, track_title, reason, created_at
                FROM blacklist
                """
            )
            await connection.execute("DROP TABLE blacklist")
            await connection.execute("ALTER TABLE blacklist_migrated RENAME TO blacklist")
            await connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_blacklist_kind ON blacklist(kind)"
            )
            await connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_blacklist_normalized_key ON blacklist(normalized_key)"
            )
            if connection.in_transaction:
                await connection.commit()
            await connection.execute("PRAGMA foreign_keys = ON")

        # Rebuild pre-existing legacy seed_artists table once on user_version < 1
        async with connection.execute("PRAGMA table_info(seed_artists)") as sa_cur:
            has_seed_artists = bool(await sa_cur.fetchall())
        if has_seed_artists:
            if connection.in_transaction:
                await connection.commit()
            await connection.execute("PRAGMA foreign_keys = OFF")
            await connection.execute(
                """
                CREATE TABLE seed_artists_migrated (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    name_normalized TEXT NOT NULL UNIQUE,
                    deezer_id TEXT,
                    priority_score REAL NOT NULL DEFAULT 0.0
                        CHECK (priority_score >= 0.0 AND priority_score <= 1.0),
                    category TEXT NOT NULL
                        CHECK (category IN ('electronic', 'general')),
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'fetched', 'failed', 'filtered_empty', 'review_only')),
                    source TEXT NOT NULL DEFAULT 'unknown',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            await connection.execute(
                """
                INSERT OR IGNORE INTO seed_artists_migrated (
                    id, name, name_normalized, deezer_id, priority_score, category, status, source, created_at, updated_at
                )
                SELECT id, name, name_normalized, deezer_id, priority_score, category, status, source, created_at, updated_at
                FROM seed_artists
                """
            )
            await connection.execute("DROP TABLE seed_artists")
            await connection.execute(
                "ALTER TABLE seed_artists_migrated RENAME TO seed_artists"
            )
            await connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_seed_artists_deezer_id ON seed_artists(deezer_id) WHERE deezer_id IS NOT NULL"
            )
            await connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_seed_artists_status_priority ON seed_artists(status, priority_score DESC)"
            )
            if connection.in_transaction:
                await connection.commit()
            await connection.execute("PRAGMA foreign_keys = ON")

        await connection.executescript(SCHEMA)
        await connection.execute("INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')")
        await connection.execute("PRAGMA user_version = 1")
        await connection.commit()
        user_version = 1
    else:
        async with connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tracks_fts'"
        ) as fts_cur:
            had_fts = await fts_cur.fetchone() is not None
        await connection.executescript(SCHEMA)
        if not had_fts:
            await connection.execute(
                "INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')"
            )
        if connection.in_transaction:
            await connection.commit()

    if user_version < 2:
        await _renormalize_ligature_keys(connection)
        if connection.in_transaction:
            await connection.commit()
        await connection.execute("PRAGMA user_version = 2")
        await connection.commit()
        user_version = 2

    if user_version < 3:
        await connection.execute("INSERT INTO tracks_fts(tracks_fts) VALUES('rebuild')")
        if connection.in_transaction:
            await connection.commit()
        await connection.execute("PRAGMA user_version = 3")
        await connection.commit()
        user_version = 3

    if user_version < 4:
        await connection.execute(
            """
            UPDATE tracks
            SET embed_source = CASE
                WHEN source = 'local' THEN 'local_segment'
                ELSE 'preview'
            END
            WHERE is_embedded = 1 AND embed_source IS NULL
            """
        )
        if connection.in_transaction:
            await connection.commit()
        await connection.execute("PRAGMA user_version = 4")
        await connection.commit()
        user_version = 4

    if user_version < 5:
        await connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_seed_artists_source_priority
                ON seed_artists(LOWER(source), priority_score DESC, name COLLATE NOCASE ASC)
            """
        )
        await connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_seed_artists_status_source_priority
                ON seed_artists(status, LOWER(source), priority_score DESC, name COLLATE NOCASE ASC)
            """
        )
        await connection.execute(
            """
            UPDATE seed_artists
            SET source = 'liked-artist', updated_at = CURRENT_TIMESTAMP
            WHERE LOWER(source) IN ('liked-related', 'deezer-graph', 'itunes-snowball')
              AND EXISTS (
                  SELECT 1 FROM liked_artists la
                  WHERE la.normalized_key = seed_artists.name_normalized
              )
            """
        )
        await connection.execute(
            """
            UPDATE seed_artists
            SET source = 'local-library', updated_at = CURRENT_TIMESTAMP
            WHERE LOWER(source) = 'liked-related'
              AND NOT EXISTS (
                  SELECT 1 FROM liked_artists la
                  WHERE la.normalized_key = seed_artists.name_normalized
              )
              AND EXISTS (
                  SELECT 1 FROM tracks t
                  WHERE t.source = 'local'
                    AND instr(t.normalized_key, '|') > 1
                    AND substr(t.normalized_key, 1, instr(t.normalized_key, '|') - 1) = seed_artists.name_normalized
              )
            """
        )
        if connection.in_transaction:
            await connection.commit()
        await connection.execute("PRAGMA user_version = 5")
        await connection.commit()
        user_version = 5

    if user_version < 6:
        await connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_tracks_maest_pending
                ON tracks(maest_embedded, index_failures, created_at, id)
            """
        )
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS artist_mbid_cache (
                normalized_key TEXT PRIMARY KEY,
                artist_name TEXT NOT NULL,
                mbid TEXT,
                resolved_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        if connection.in_transaction:
            await connection.commit()
        await connection.execute("PRAGMA user_version = 6")
        await connection.commit()
        user_version = 6

    if user_version < 7:
        await connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_tracks_muq_pending
                ON tracks(muq_mulan_embedded, muq_large_embedded, index_failures, created_at, id)
            """
        )
        await connection.execute(
            """
            UPDATE tracks
            SET is_embedded = CASE
                WHEN maest_embedded = 1 OR muq_mulan_embedded = 1 OR muq_large_embedded = 1 THEN 1
                ELSE 0
            END
            """
        )
        await connection.execute(
            """
            UPDATE set_passages
            SET embedding = NULL
            WHERE set_id IN (SELECT id FROM dj_sets WHERE embedding_model = 'clap')
            """
        )
        if connection.in_transaction:
            await connection.commit()
        await connection.execute("PRAGMA user_version = 7")
        await connection.commit()
        user_version = 7

    await connection.execute("PRAGMA foreign_keys = ON")


class SQLiteClient:
    """Async SQLite client with one serialized write connection and a WAL read pool.

    For file-backed databases, non-transactional reads (`fetchone`, `fetchall`)
    check out a ``query_only=ON`` connection from a bounded read pool so UI and
    catalog queries do not stall behind open write transactions. ``:memory:``
    databases keep a single shared connection under ``_lock``.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        read_pool_size: int = 2,
        read_only: bool = False,
        initialize_schema: bool = True,
        required_tracks_columns: Sequence[str] = (),
    ) -> None:
        raw_path = str(db_path)
        self._is_memory = ":memory:" in raw_path or "mode=memory" in raw_path
        if read_only and self._is_memory:
            raise ValueError("read_only=True is not supported for :memory: databases")
        if not initialize_schema and self._is_memory:
            raise ValueError(
                "initialize_schema=False is not supported for :memory: databases"
            )
        self._path = Path(db_path)
        self._read_pool_size = max(1, read_pool_size)
        self._read_only = read_only
        self._initialize_schema = initialize_schema
        self._required_tracks_columns = tuple(required_tracks_columns)
        self._connection: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._read_pool: asyncio.Queue[aiosqlite.Connection] | None = None
        self._read_connections: list[aiosqlite.Connection] = []

    @property
    def path(self) -> Path:
        """Filesystem path of the SQLite database."""
        return self._path

    @property
    def connection(self) -> aiosqlite.Connection:
        """Return the live connection, raising when not connected."""
        if self._connection is None:
            raise RuntimeError("SQLiteClient is not connected")
        return self._connection

    @staticmethod
    async def _configure_connection(
        connection: aiosqlite.Connection, *, read_only: bool = False
    ) -> None:
        if not read_only:
            await connection.execute("PRAGMA journal_mode=WAL")
        await connection.execute("PRAGMA foreign_keys=ON")
        await connection.execute("PRAGMA busy_timeout=5000")
        await connection.execute("PRAGMA synchronous=NORMAL")
        await connection.execute("PRAGMA cache_size=-65536")
        await connection.execute("PRAGMA temp_store=MEMORY")
        with contextlib.suppress(aiosqlite.Error):
            await connection.execute("PRAGMA mmap_size=268435456")
        if read_only:
            await connection.execute("PRAGMA query_only=ON")

    @staticmethod
    async def _configure_existing_connection(connection: aiosqlite.Connection) -> None:
        """Apply runtime pragmas to an existing DB without changing journal_mode."""
        await connection.execute("PRAGMA foreign_keys=ON")
        await connection.execute("PRAGMA busy_timeout=5000")
        await connection.execute("PRAGMA synchronous=NORMAL")
        await connection.execute("PRAGMA cache_size=-65536")
        await connection.execute("PRAGMA temp_store=MEMORY")
        with contextlib.suppress(aiosqlite.Error):
            await connection.execute("PRAGMA mmap_size=268435456")

    async def _validate_existing_tracks_schema(
        self, connection: aiosqlite.Connection
    ) -> None:
        async with connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tracks'"
        ) as cursor:
            if await cursor.fetchone() is None:
                raise FileNotFoundError(
                    f"SQLite database missing 'tracks' table: {self._path}"
                )
        if not self._required_tracks_columns:
            return
        async with connection.execute("PRAGMA table_info(tracks)") as cursor:
            columns = {str(row[1]) for row in await cursor.fetchall()}
        missing = [c for c in self._required_tracks_columns if c not in columns]
        if missing:
            raise ValueError(
                f"SQLite 'tracks' table missing required column(s) "
                f"{', '.join(missing)} in {self._path}"
            )

    async def connect(self) -> None:
        """Open the database, optionally initializing/migrating schema."""
        if self._connection is not None:
            return
        if self._read_only:
            if not self._path.is_file():
                raise FileNotFoundError(f"SQLite database not found: {self._path}")
            connection = await aiosqlite.connect(
                f"{self._path.resolve().as_uri()}?mode=ro",
                uri=True,
            )
            connection.row_factory = aiosqlite.Row
            self._connection = connection
            try:
                await self._configure_connection(connection, read_only=True)
                await self._validate_existing_tracks_schema(connection)
            except BaseException:
                await self.close()
                raise
            return

        if not self._initialize_schema:
            if not self._path.is_file():
                raise FileNotFoundError(f"SQLite database not found: {self._path}")
        elif not self._is_memory:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        connection = await aiosqlite.connect(str(self._path))
        connection.row_factory = aiosqlite.Row
        self._connection = connection
        try:
            if self._initialize_schema:
                await self._configure_connection(connection, read_only=False)
                await _migrate(connection)
            else:
                await self._validate_existing_tracks_schema(connection)
                await self._configure_existing_connection(connection)

            if not self._is_memory:
                pool: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue(
                    maxsize=self._read_pool_size
                )
                for _ in range(self._read_pool_size):
                    reader = await aiosqlite.connect(str(self._path))
                    reader.row_factory = aiosqlite.Row
                    self._read_connections.append(reader)
                    await self._configure_connection(reader, read_only=True)
                    pool.put_nowait(reader)
                self._read_pool = pool
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        """Close the write and pooled read connections cleanly."""
        self._read_pool = None
        readers = list(self._read_connections)
        self._read_connections.clear()
        conn = self._connection
        self._connection = None
        for reader in readers:
            with contextlib.suppress(Exception):
                await reader.close()
        if conn is not None:
            await conn.close()

    @asynccontextmanager
    async def _acquire_reader(self) -> AsyncIterator[aiosqlite.Connection]:
        pool = self._read_pool
        if pool is None:
            async with self._lock:
                yield self.connection
            return
        reader = await pool.get()
        try:
            yield reader
        finally:
            pool.put_nowait(reader)

    async def _execute_committed(
        self,
        operation: Callable[[aiosqlite.Connection], Awaitable[aiosqlite.Cursor]],
    ) -> aiosqlite.Cursor:
        """Run a write operation and commit atomically, rolling back on any failure."""
        if self._read_only:
            raise RuntimeError("SQLiteClient is opened in read-only mode")
        async with self._lock:
            connection = self.connection
            try:
                cursor = await operation(connection)
                await connection.commit()
                return cursor
            except BaseException:
                rollback_task = asyncio.create_task(connection.rollback())
                try:
                    while not rollback_task.done():
                        with contextlib.suppress(asyncio.CancelledError):
                            await asyncio.shield(rollback_task)
                except Exception:
                    LOGGER.debug(
                        "Suppressed secondary SQLite rollback failure",
                        exc_info=True,
                    )
                finally:
                    if rollback_task.done() and not rollback_task.cancelled():
                        # Retrieve secondary rollback exception so Python doesn't log unretrieved task errors.
                        with contextlib.suppress(Exception):
                            rollback_task.exception()
                raise

    async def execute(
        self,
        sql: str,
        parameters: Sequence[Any] = (),
    ) -> aiosqlite.Cursor:
        """Execute one statement and commit."""
        params = tuple(parameters)
        return await self._execute_committed(lambda conn: conn.execute(sql, params))

    async def executemany(
        self,
        sql: str,
        parameters: Sequence[Sequence[Any]],
    ) -> aiosqlite.Cursor:
        """Execute one statement for many parameter rows and commit."""
        return await self._execute_committed(
            lambda conn: conn.executemany(sql, parameters)
        )

    async def fetchone(
        self,
        sql: str,
        parameters: Sequence[Any] = (),
    ) -> aiosqlite.Row | None:
        """Return the first row, if any."""
        async with (
            self._acquire_reader() as connection,
            connection.execute(sql, tuple(parameters)) as cursor,
        ):
            return await cursor.fetchone()

    async def fetchall(
        self,
        sql: str,
        parameters: Sequence[Any] = (),
    ) -> list[aiosqlite.Row]:
        """Return every row."""
        async with (
            self._acquire_reader() as connection,
            connection.execute(sql, tuple(parameters)) as cursor,
        ):
            return list(await cursor.fetchall())

    @asynccontextmanager
    async def transaction(
        self,
        *,
        outcome: dict[str, bool] | None = None,
    ) -> AsyncIterator[aiosqlite.Connection]:
        """Run a group of statements atomically on the raw connection.

        When ``outcome`` is provided, ``outcome["committed"]`` records whether
        ``commit()`` actually completed even if ``CancelledError`` arrived while
        commit was already executing.
        """
        if self._read_only:
            raise RuntimeError("SQLiteClient is opened in read-only mode")
        async with self._lock:
            connection = self.connection
            if outcome is not None:
                outcome["committed"] = False
            committed = False
            try:
                if not getattr(connection, "in_transaction", False):
                    await connection.execute("BEGIN IMMEDIATE")
                yield connection
                commit_task = asyncio.create_task(connection.commit())
                try:
                    await asyncio.shield(commit_task)
                    committed = True
                    if outcome is not None:
                        outcome["committed"] = True
                except asyncio.CancelledError:
                    while not commit_task.done():
                        with contextlib.suppress(asyncio.CancelledError):
                            await asyncio.shield(commit_task)
                    if not commit_task.cancelled() and commit_task.exception() is None:
                        committed = True
                        if outcome is not None:
                            outcome["committed"] = True
                    raise
            except BaseException:
                if not committed:
                    rollback_task = asyncio.create_task(connection.rollback())
                    try:
                        while not rollback_task.done():
                            with contextlib.suppress(asyncio.CancelledError):
                                await asyncio.shield(rollback_task)
                    except Exception:
                        LOGGER.warning(
                            "Suppressed secondary SQLite rollback failure in transaction()",
                            exc_info=True,
                        )
                    finally:
                        if rollback_task.done() and not rollback_task.cancelled():
                            with contextlib.suppress(Exception):
                                rollback_task.exception()
                raise
