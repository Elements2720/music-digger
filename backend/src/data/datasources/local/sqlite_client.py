"""Async SQLite connection and schema management.

The database is a single local file (``storage/app.db`` by default). WAL mode
lets the CLI and a future API process read while a metadata batch is writing,
without ever loading the catalog into memory.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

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

CREATE TABLE IF NOT EXISTS dj_sets (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    source_url TEXT,
    duration_sec REAL,
    artist TEXT,
    thumbnail_url TEXT,
    bpm_min REAL,
    bpm_max REAL,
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
CREATE TRIGGER IF NOT EXISTS trg_liked_artists_rev_del AFTER DELETE ON liked_artists
BEGIN
    INSERT INTO cache_revisions(scope, revision) VALUES ('liked_artists', 1)
    ON CONFLICT(scope) DO UPDATE SET revision = revision + 1, updated_at = CURRENT_TIMESTAMP;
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


async def _migrate(connection: aiosqlite.Connection) -> None:
    """Apply additive migrations for databases created by earlier phases."""
    migrations: dict[str, tuple[tuple[str, str], ...]] = {
        "tracks": _TRACK_COLUMN_MIGRATIONS,
        "dj_sets": _DJ_SET_COLUMN_MIGRATIONS,
        "set_passages": _SET_PASSAGE_COLUMN_MIGRATIONS,
        "cleanup_runs": _CLEANUP_RUN_COLUMN_MIGRATIONS,
    }
    migrated_any = False
    for table, columns in migrations.items():
        async with connection.execute(f"PRAGMA table_info({table})") as cursor:
            existing = {row[1] for row in await cursor.fetchall()}
        if not existing:
            continue  # fresh table; the schema script creates everything
        for name, ddl in columns:
            if name not in existing:
                await connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
                migrated_any = True

    # Ensure blacklist table enforces composite UNIQUE(kind, normalized_key)
    async with connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='blacklist'"
    ) as cursor:
        bl_row = await cursor.fetchone()
    if bl_row and bl_row[0] and "UNIQUE(kind, normalized_key)" not in bl_row[0]:
        await connection.execute("PRAGMA foreign_keys = OFF")
        await connection.execute("""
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
        """)
        await connection.execute("""
            INSERT OR IGNORE INTO blacklist_migrated (
                id, kind, normalized_key, display_name, artist_name, track_title, reason, created_at
            )
            SELECT id, kind, normalized_key, display_name, artist_name, track_title, reason, created_at
            FROM blacklist
        """)
        await connection.execute("DROP TABLE blacklist")
        await connection.execute("ALTER TABLE blacklist_migrated RENAME TO blacklist")
        await connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_blacklist_kind ON blacklist(kind)"
        )
        await connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_blacklist_normalized_key ON blacklist(normalized_key)"
        )
        await connection.execute("PRAGMA foreign_keys = ON")
        migrated_any = True

    # Ensure seed_artists supports 'filtered_empty' and 'review_only' statuses
    async with connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='seed_artists'"
    ) as cursor:
        sa_row = await cursor.fetchone()
    if sa_row and sa_row[0] and "'filtered_empty'" not in sa_row[0]:
        await connection.execute("PRAGMA foreign_keys = OFF")
        await connection.execute("""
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
        """)
        await connection.execute("""
            INSERT INTO seed_artists_migrated (
                id, name, name_normalized, deezer_id, priority_score, category, status, source, created_at, updated_at
            )
            SELECT id, name, name_normalized, deezer_id, priority_score, category, status, source, created_at, updated_at
            FROM seed_artists
        """)
        await connection.execute("DROP TABLE seed_artists")
        await connection.execute("ALTER TABLE seed_artists_migrated RENAME TO seed_artists")
        await connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_seed_artists_deezer_id ON seed_artists(deezer_id) WHERE deezer_id IS NOT NULL"
        )
        await connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_seed_artists_status_priority ON seed_artists(status, priority_score DESC)"
        )
        await connection.execute("PRAGMA foreign_keys = ON")
        migrated_any = True

    if migrated_any:
        await connection.commit()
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
        try:
            await connection.execute("PRAGMA mmap_size=268435456")
        except aiosqlite.Error:
            pass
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
        try:
            await connection.execute("PRAGMA mmap_size=268435456")
        except aiosqlite.Error:
            pass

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
                # Migrate BEFORE the schema script: SCHEMA creates indexes that
                # reference columns (e.g. `source`) which a Phase 2 database may lack.
                await _migrate(connection)
                await connection.executescript(SCHEMA)
                await connection.commit()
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
            try:
                await reader.close()
            except Exception:
                pass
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
                rollback_task = asyncio.ensure_future(connection.rollback())
                try:
                    while not rollback_task.done():
                        try:
                            await asyncio.shield(rollback_task)
                        except asyncio.CancelledError:
                            pass
                except Exception:
                    pass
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
                yield connection
                commit_task = asyncio.ensure_future(connection.commit())
                try:
                    await asyncio.shield(commit_task)
                    committed = True
                    if outcome is not None:
                        outcome["committed"] = True
                except asyncio.CancelledError:
                    while not commit_task.done():
                        try:
                            await asyncio.shield(commit_task)
                        except asyncio.CancelledError:
                            pass
                    if not commit_task.cancelled() and commit_task.exception() is None:
                        committed = True
                        if outcome is not None:
                            outcome["committed"] = True
                    raise
            except BaseException:
                if not committed:
                    rollback_task = asyncio.ensure_future(connection.rollback())
                    while not rollback_task.done():
                        try:
                            await asyncio.shield(rollback_task)
                        except asyncio.CancelledError:
                            pass
                raise
