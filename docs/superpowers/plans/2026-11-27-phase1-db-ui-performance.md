# Phase 1 Database, Library & Dashboard Performance Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make Dashboard initial render and Library browsing fast at 331k+ tracks by fixing SQLite indexes/concurrency, paginating Library in 50-artist chunks with decoupled taste/genre endpoints, splitting Dashboard counts/recent tracks from heavy analytics, routing `<TopPicks />` through opt-in LanceDB IVF-PQ search, and sharing background vector-index maintenance across CLI and API writers.

**Architecture:** Clean Architecture dependencies point strictly inward (`presentation -> domain <- data`, wired only in `container.py`). New repository capabilities live as explicit contracts with defaults on `ITrackRepository` (`domain/interfaces/repositories.py`, stdlib-only). SQLite gains additive indexes verified via `EXPLAIN QUERY PLAN` and a 2-connection read pool for file-backed DBs, while `track_vectors` moves IVF-PQ index maintenance off the per-batch write path into a shared completion lifecycle that preserves `set_vectors` auto-indexing.

**Tech Stack:** Python 3.11+, aiosqlite (SQLite 3.50.4 WAL), LanceDB 0.41.0 + PyArrow + NumPy, FastAPI, React 19 + TypeScript + Vite, pytest + pytest-asyncio.

**Spec:** [docs/superpowers/specs/2026-11-27-phase1-db-ui-performance-design.md](file:///g:/AI/Projects/muisc-digger/docs/superpowers/specs/2026-11-27-phase1-db-ui-performance-design.md)

## Global Constraints

- `backend/src/domain/` MUST import only the Python standard library (`tests/domain/test_domain_purity.py` AST check must stay green).
- `presentation/` MUST never import concrete `data/` implementations (`container.py` is the sole Composition Root).
- Existing API and repository defaults remain backwards-compatible (`include_taste=True` default on repository and `GET /api/catalog/artists`; `approx=False` default on `GET /api/catalog/taste-ranking`; caller `limit` honored without hardcoding `<= 50`).
- Target hardware budget: 16 GB RAM, Ryzen 5 5600X (6C/12T), GTX 1660 Super (6 GB VRAM), Windows/Linux native processes (no Docker).
- Never use `cleanup_older_than=0` or `delete_unverified=True` in LanceDB `optimize()` so concurrent readers never hit missing version files.
- Never modify live user data in `storage/` during automated unit tests; use temp directories (`tmp_path`) and fakes.

## Review Focus

- **Taste sort ordering & filtered hydration:** An artist with the highest taste score but fewer tracks than the runner-up, queried with `min_year` / `genre` / `source` filters, must appear first in `sort="taste_desc"`, reflect filtered track counts, and carry populated `sample_track_id`, `sample_track_title`, and `artwork_url` (pinned in Task 5).
- **Remote-only artists & `max_per_artist` with `mode="local"`:** Remote-only artists (`source="itunes"`) must still receive taste scores in `get_artist_taste_scores(mode="local")`, and `get_track_taste_ranking(mode="local", max_per_artist=1)` must still cap repeated remote artists (pinned in Task 4).
- **Caller `limit > 50` and `liked_only` browse without global scoring:** `list_artists_summary` must honor `limit=500` / `limit=100_000` and filter `liked_only=True` on non-taste sorts with `include_taste=False` without invoking `get_artist_taste_scores` (pinned in Task 5).
- **`FetchArtistTracks` wiring & `set_vectors` / CLI index maintenance:** `Container` must wire live `IndexCatalog` (not `None`) into `FetchArtistTracks`; `track_vectors` defers indexing to writer completion (`IndexCatalog`, `ImportLocalLibrary`) + `close()` wait, while `set_vectors` keeps `auto_index_on_upsert=True` (pinned in Task 3).
- **UI resilience to slow/failed secondary requests:** Slow or failing `/api/catalog/artists/taste-badges` or `/api/catalog/analytics` must leave the 50 Library artist rows and Dashboard KPI counts + 12 recent tracks + `<TopPicks />` visible and interactive (pinned in Task 7 & Task 8).

---

### Task 1: SQLite Indexes, PRAGMAs & Concurrent Read Pool

**Files:**
- Modify: `backend/src/data/datasources/local/sqlite_client.py:68-90,252-360`
- Create: `backend/tests/data/test_sqlite_client.py`

**Interfaces:**
- Produces: `SQLiteClient` with concurrent 2-connection read pool for file-backed DBs (`fetchone`, `fetchall` run without acquiring `self._lock` when pooled; `execute`, `executemany`, `transaction` stay serialized under `self._lock`), performance PRAGMAs (`cache_size=-65536`, `temp_store=MEMORY`, best-effort `mmap_size=268435456`), and 7 additive `tracks` indexes in `SCHEMA`.

- [x] **Step 1: Write failing tests for SQLite indexes, `EXPLAIN QUERY PLAN`, and concurrent reads**

Create `backend/tests/data/test_sqlite_client.py`:
```python
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from data.datasources.local.sqlite_client import SQLiteClient


async def test_connect_creates_phase1_indexes_and_sets_pragmas(tmp_path: Path) -> None:
    client = SQLiteClient(tmp_path / "app.db")
    await client.connect()
    try:
        rows = await client.fetchall(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='tracks'"
        )
        names = {str(r["name"]) for r in rows}
        expected = {
            "idx_tracks_artist",
            "idx_tracks_artist_art",
            "idx_tracks_embedded_recent",
            "idx_tracks_embedded_updated",
            "idx_tracks_camelot_nonempty",
            "idx_tracks_genre_nonempty",
            "idx_tracks_unembedded_queue",
        }
        assert expected <= names

        temp_store = await client.fetchone("PRAGMA temp_store")
        cache_size = await client.fetchone("PRAGMA cache_size")
        assert temp_store is not None and int(temp_store[0]) == 2  # MEMORY
        assert cache_size is not None and int(cache_size[0]) == -65536
    finally:
        await client.close()


async def test_explain_query_plan_avoids_temp_sort_for_hot_queries(
    tmp_path: Path,
) -> None:
    client = SQLiteClient(tmp_path / "app.db")
    await client.connect()
    try:
        recent_plan = await client.fetchall(
            "EXPLAIN QUERY PLAN "
            "SELECT * FROM tracks WHERE is_embedded = 1 "
            "ORDER BY CASE WHEN bpm IS NULL OR bpm = '' THEN 1 ELSE 0 END, "
            "updated_at DESC, id DESC LIMIT 12"
        )
        recent_details = " ".join(str(r["detail"]) for r in recent_plan)
        assert "idx_tracks_embedded_recent" in recent_details
        assert "USE TEMP B-TREE FOR ORDER BY" not in recent_details

        art_plan = await client.fetchall(
            "EXPLAIN QUERY PLAN "
            "SELECT artwork_url FROM tracks "
            "WHERE artist = ? AND artwork_url IS NOT NULL "
            "ORDER BY updated_at DESC LIMIT 1",
            ("Solomun",),
        )
        art_details = " ".join(str(r["detail"]) for r in art_plan)
        assert "idx_tracks_artist_art" in art_details
        assert "USE TEMP B-TREE FOR ORDER BY" not in art_details

        queue_plan = await client.fetchall(
            "EXPLAIN QUERY PLAN "
            "SELECT * FROM tracks "
            "WHERE is_embedded = 0 AND preview_url IS NOT NULL AND index_failures < 3 "
            "ORDER BY created_at, id LIMIT 32"
        )
        queue_details = " ".join(str(r["detail"]) for r in queue_plan)
        assert "idx_tracks_unembedded_queue" in queue_details
        assert "USE TEMP B-TREE FOR ORDER BY" not in queue_details
    finally:
        await client.close()


async def test_reads_do_not_block_behind_open_write_transaction(
    tmp_path: Path,
) -> None:
    client = SQLiteClient(tmp_path / "app.db")
    await client.connect()
    try:
        await client.execute(
            "INSERT INTO tracks (id, title, artist, normalized_key) "
            "VALUES ('t1', 'Song', 'Artist', 'artist|song')"
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold_writer() -> None:
            async with client.transaction() as conn:
                await conn.execute(
                    "INSERT INTO tracks (id, title, artist, normalized_key) "
                    "VALUES ('t2', 'Other', 'Artist', 'artist|other')"
                )
                entered.set()
                await release.wait()

        writer_task = asyncio.create_task(hold_writer())
        await entered.wait()
        try:
            row = await asyncio.wait_for(
                client.fetchone("SELECT id FROM tracks WHERE id = 't1'"),
                timeout=1.0,
            )
            assert row is not None and row["id"] == "t1"
        finally:
            release.set()
            await writer_task
    finally:
        await client.close()
```

- [x] **Step 2: Run tests to verify failure**

Run: `cd backend && uv run pytest tests/data/test_sqlite_client.py -v`
Expected: FAIL with missing indexes / `USE TEMP B-TREE FOR ORDER BY` / `TimeoutError` on `hold_writer`.

- [x] **Step 3: Add indexes, PRAGMAs, and 2-connection read pool to `SQLiteClient`**

In `backend/src/data/datasources/local/sqlite_client.py`:
- Append the 7 indexes (`idx_tracks_artist`, `idx_tracks_artist_art`, `idx_tracks_embedded_recent`, `idx_tracks_embedded_updated`, `idx_tracks_camelot_nonempty`, `idx_tracks_genre_nonempty`, `idx_tracks_unembedded_queue`) to `SCHEMA`.
- Extract `_configure_connection(connection, *, read_only: bool = False)` applying `PRAGMA journal_mode=WAL` (when not read-only), `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=5000`, `PRAGMA synchronous=NORMAL`, `PRAGMA cache_size=-65536`, `PRAGMA temp_store=MEMORY`, best-effort `PRAGMA mmap_size=268435456` (suppress `aiosqlite.Error`), and `PRAGMA query_only=ON` when `read_only=True`.
- Add `_read_pool: asyncio.Queue[aiosqlite.Connection] | None` and `_read_connections: list[aiosqlite.Connection]`: when `str(self._path) != ":memory:"` and `"mode=memory"` not in `str(self._path)`, open 2 read-only connections into `_read_pool` in `connect()`, use `_acquire_read_connection()` context manager in `fetchone` and `fetchall` (falling back to `self._lock` + `self.connection` for `:memory:`), and close all pooled read connections in `close()`.

- [x] **Step 4: Run tests to verify pass**

Run: `cd backend && uv run pytest tests/data/test_sqlite_client.py tests/data/test_sqlite_seed_repository.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add backend/src/data/datasources/local/sqlite_client.py backend/tests/data/test_sqlite_client.py
git commit -m "perf(sqlite): add Phase 1 indexes, PRAGMAs, and concurrent read pool"
```

---

### Task 2: Explicit `ITrackRepository` Contracts & Test Double Alignment

**Files:**
- Modify: `backend/src/domain/interfaces/repositories.py:70-240`
- Modify: `backend/tests/presentation/api_fakes.py:338-473`
- Modify: `backend/tests/domain/test_manage_catalog.py:147-239`

**Interfaces:**
- Produces on `ITrackRepository` (`backend/src/domain/interfaces/repositories.py`):
  - `list_artists_summary(..., include_taste: bool = True) -> tuple[Sequence[ArtistSummary], int]`
  - `list_artists_summary_by_names(..., min_year: int | None = None, taste_scores: Mapping[str, float | None] | None = None, liked_artist_keys: frozenset[str] = frozenset()) -> tuple[Sequence[ArtistSummary], int]`
  - `get_track_taste_ranking(...) -> dict[str, float]` (default `return {}`)
  - `find_taste_matches(*, mode: Literal["local", "liked", "both"] = "both", liked_artist_keys: frozenset[str] = frozenset(), genre: str | None = None, source: str | None = None, liked_weight: float = 2.0, local_weight: float = 1.0, max_per_artist: int = 0, hide_heard: bool = False, exclude_local: bool = False, bpm_min: float | None = None, bpm_max: float | None = None, seed_artist: str | None = None, limit: int = 50, approx: bool = False) -> Sequence[tuple[str, float]]` (default calls `get_track_taste_ranking`, sorts descending, slices `[:limit]`)
  - `get_artist_taste_scores_for_artists(artist_names: Sequence[str], *, mode: Literal["local", "liked", "both"] = "both", liked_artist_keys: frozenset[str] = frozenset()) -> dict[str, float]` (default `return {}`)
  - `get_top_genres(limit: int = 50) -> Sequence[GenreStat]` (default `return ()`)
  - `get_cached_catalog_analytics() -> CatalogAnalytics | None` (default `return None`)
  - `get_heard_ids_for(track_ids: Sequence[str]) -> frozenset[str]` (default filters `await self.get_heard_ids()`)
  - `count_heard() -> int` (default `return len(await self.get_heard_ids())`)
  - `ensure_vector_index(*, wait: bool = False) -> bool` (default `return False`)
- Produces on `ISeedRepository`:
  - `get_dashboard_counts() -> dict[str, int]` (default aggregates `count()`, `count_by_status(...)`, `count_by_category(...)`)

- [x] **Step 1: Write failing test pinning `ITrackRepository` contracts & `FakeTrackRepository` parity**

Add to `backend/tests/domain/test_interfaces.py`:
```python
def test_track_repository_exposes_phase1_default_contracts() -> None:
    for method in (
        "get_track_taste_ranking",
        "find_taste_matches",
        "get_artist_taste_scores_for_artists",
        "get_top_genres",
        "get_heard_ids_for",
        "count_heard",
        "ensure_vector_index",
    ):
        assert hasattr(ITrackRepository, method)
        assert method not in ITrackRepository.__abstractmethods__
```

- [x] **Step 2: Run test to verify it fails**

Run: `cd backend && uv run pytest tests/domain/test_interfaces.py::test_track_repository_exposes_phase1_default_contracts -v`
Expected: FAIL with AssertionError.

- [x] **Step 3: Update `ITrackRepository` and test doubles**

- Add the default methods and `include_taste: bool = True` / `min_year: int | None = None` parameters in `backend/src/domain/interfaces/repositories.py` (keeping imports strictly stdlib + intra-domain `GenreStat`).
- Update `FakeTrackRepository.list_artists_summary` and `list_artists_summary_by_names` in `backend/tests/presentation/api_fakes.py` and `backend/tests/domain/test_manage_catalog.py` to accept `include_taste: bool = True` and `min_year: int | None = None`, and implement `get_dashboard_counts()` on `FakeSeedRepository` in `backend/tests/presentation/api_fakes.py`.

- [x] **Step 4: Run domain interface and purity tests**

Run: `cd backend && uv run pytest tests/domain/test_interfaces.py tests/domain/test_domain_purity.py tests/domain/test_manage_catalog.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add backend/src/domain/interfaces/repositories.py backend/tests/domain/test_interfaces.py backend/tests/presentation/api_fakes.py backend/tests/domain/test_manage_catalog.py
git commit -m "feat(domain): formalize Phase 1 ITrackRepository contracts"
```

---

### Task 3: LanceDB Background Index Maintenance, Shutdown Wait & `Container` Wiring Fix

**Files:**
- Modify: `backend/src/data/datasources/local/lancedb_client.py:65-145,342-388`
- Modify: `backend/src/data/repositories/track_repository.py` (add `ensure_vector_index`)
- Modify: `backend/src/container.py:282-475`
- Modify: `backend/src/domain/use_cases/index_catalog.py:210-220`
- Modify: `backend/src/domain/use_cases/import_local_library.py:255-285`
- Modify: `backend/src/presentation/api/app.py:70-95`
- Create: `backend/tests/data/test_lancedb_client.py`
- Modify: `backend/tests/domain/test_index_catalog.py`, `backend/tests/domain/test_import_local_library.py`

**Interfaces:**
- Produces:
  - `LanceDBClient(..., auto_index_on_upsert: bool = True)`
  - `LanceDBClient.schedule_index_maintenance(min_unindexed: int = 2000) -> asyncio.Task[bool] | None`
  - `LanceDBClient.ensure_index_up_to_date(*, min_unindexed: int = 2000, wait: bool = True) -> bool`
  - `LanceDBClient.close()` awaiting any active maintenance task
  - `HybridTrackRepository.ensure_vector_index(*, wait: bool = False) -> bool`

- [x] **Step 1: Write failing tests for LanceDB deferred maintenance, `set_vectors` preservation, writer completion triggers, and `FetchArtistTracks` wiring**

Create `backend/tests/data/test_lancedb_client.py`:
```python
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

import numpy as np

from container import Container
from data.datasources.local.lancedb_client import LanceDBClient


async def test_auto_index_on_upsert_disabled_skips_batch_maintenance_and_close_waits(
    tmp_path: Path,
) -> None:
    client = LanceDBClient(
        tmp_path / "lancedb",
        vector_dimension=64,
        auto_index_on_upsert=False,
    )
    await client.connect()
    rows = [
        {"id": f"t:{i}", "vector": np.random.randn(64).astype(np.float16).tolist()}
        for i in range(60)
    ]
    with patch.object(client, "maybe_create_index") as mocked:
        await client.upsert_many(rows)
        mocked.assert_not_called()

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_maintain() -> bool:
        started.set()
        await release.wait()
        return True

    with patch.object(client, "_run_index_maintenance", side_effect=slow_maintain):
        task = client.schedule_index_maintenance(min_unindexed=1)
        assert task is not None
        await started.wait()
        close_task = asyncio.create_task(client.close())
        await asyncio.sleep(0.02)
        assert not close_task.done()
        release.set()
        await close_task
        assert task.done()


async def test_set_vectors_keeps_auto_index_on_upsert_true_and_fetch_artist_is_wired(
    tmp_path: Path,
) -> None:
    from container import Settings

    base = Settings.from_env(tmp_path)
    container = Container(base)
    await container.start()
    try:
        assert container.vectors is not None
        assert container.set_vectors is not None
        assert container.vectors._auto_index_on_upsert is False
        assert container.set_vectors._auto_index_on_upsert is True
        assert container.fetch_artist_tracks is not None
        assert container.fetch_artist_tracks._index_catalog is container.index_catalog
    finally:
        await container.close()


async def test_ensure_index_up_to_date_optimizes_unindexed_rows(tmp_path: Path) -> None:
    client = LanceDBClient(
        tmp_path / "lancedb",
        vector_dimension=64,
        auto_index_on_upsert=False,
    )
    await client.connect()
    try:
        initial = [
            {"id": f"t:{i}", "vector": np.random.randn(64).astype(np.float16).tolist()}
            for i in range(500)
        ]
        await client.upsert_many(initial)
        # Force index creation with threshold=100 for unit test speed
        assert await client.ensure_index_up_to_date(
            min_unindexed=10, index_threshold=100, wait=True
        )
        more = [
            {
                "id": f"t:{500 + i}",
                "vector": np.random.randn(64).astype(np.float16).tolist(),
            }
            for i in range(50)
        ]
        await client.upsert_many(more)
        assert await client.ensure_index_up_to_date(
            min_unindexed=10, index_threshold=100, wait=True
        )
        table = await client._ensure_table()
        indices = list(table.list_indices())
        assert indices
        stats = table.index_stats(indices[0].name)
        assert stats is not None
        assert stats.num_unindexed_rows == 0
    finally:
        await client.close()
```

Also add completion-hook assertions to `backend/tests/domain/test_index_catalog.py` and `backend/tests/domain/test_import_local_library.py` verifying `ensure_vector_index` is called once after `processed > 0` (and skipped when `processed == 0`).

- [x] **Step 2: Run tests to verify failure**

Run: `cd backend && uv run pytest tests/data/test_lancedb_client.py -v`
Expected: FAIL with `TypeError` on `auto_index_on_upsert` / missing methods.

- [x] **Step 3: Implement LanceDB background maintenance, repository delegation, completion hooks, and `container.py` wiring fix**

- In `backend/src/data/datasources/local/lancedb_client.py`:
  - Add `auto_index_on_upsert: bool = True` to `__init__`, plus `self._maintenance_lock = asyncio.Lock()` and `self._maintenance_task: asyncio.Task[bool] | None = None`.
  - In `upsert_many`, call `await self.maybe_create_index()` only when `self._auto_index_on_upsert` is `True`.
  - Add `_run_index_maintenance(min_unindexed: int = 2000, index_threshold: int = INDEX_THRESHOLD) -> bool` (guarded by `_maintenance_lock`):
    - Returns `False` if `self._db is None` or `self._table is None`.
    - Checks `count_rows() <= index_threshold`; checks `list_indices()` and `index_stats`: creates IVF-PQ if no index exists, else if `num_unindexed_rows >= min_unindexed` runs `table.optimize()` (with default `cleanup_older_than=None`, `delete_unverified=False`), or `create_index(..., replace=True)` if `row_count >= max(index_threshold * 3, num_indexed_rows * 3)`.
  - Add `schedule_index_maintenance(min_unindexed: int = 2000, index_threshold: int = INDEX_THRESHOLD)` (returns existing active task if still running, otherwise creates a background `asyncio.Task`) and `ensure_index_up_to_date(..., wait: bool = True) -> bool`.
  - In `close()`, await `self._maintenance_task` (ignoring `CancelledError` only if cancelled externally? Wait: handle cleanly and clear references).
- In `HybridTrackRepository`: implement `ensure_vector_index(self, *, wait: bool = False) -> bool` delegating to `await self._vectors.ensure_index_up_to_date(wait=wait)`.
- In `IndexCatalog.execute`: when `counters.processed > 0`, call `await self._track_repository.ensure_vector_index(wait=False)` before returning `IndexResult`.
- In `ImportLocalLibrary.execute`: when `processed_count > 0`, call `await self._track_repository.ensure_vector_index(wait=False)` before returning.
- In `container.py`:
  - Pass `auto_index_on_upsert=False` for `vectors = LanceDBClient(settings.lancedb_path, auto_index_on_upsert=False)` while leaving `set_vectors` default (`True`).
  - Construct `self.index_catalog = IndexCatalog(...)` **before** `self.fetch_artist_tracks = FetchArtistTracks(..., index_catalog=self.index_catalog, ...)`.
- In `backend/src/presentation/api/app.py` lifespan: after `real_container.start()`, call `await app.state.container.track_repository.ensure_vector_index(wait=False)` (non-blocking startup schedule if `track_repository` exists).

- [x] **Step 4: Run tests to verify pass**

Run: `cd backend && uv run pytest tests/data/test_lancedb_client.py tests/domain/test_index_catalog.py tests/domain/test_import_local_library.py tests/domain/test_fetch_artist_tracks.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add backend/src/data/datasources/local/lancedb_client.py backend/src/data/repositories/track_repository.py backend/src/container.py backend/src/domain/use_cases/index_catalog.py backend/src/domain/use_cases/import_local_library.py backend/src/presentation/api/app.py backend/tests/data/test_lancedb_client.py backend/tests/domain/test_index_catalog.py backend/tests/domain/test_import_local_library.py
git commit -m "perf(lancedb): move track index maintenance off per-batch upserts and fix FetchArtist wiring"
```

---

### Task 4: Taste Vector Caching, Seed/Artist Separation & Opt-In ANN `find_taste_matches`

**Files:**
- Modify: `backend/src/data/datasources/local/lancedb_client.py` (add `compute_taste_vector` & `score_track_ids_against_vector` helpers)
- Modify: `backend/src/data/repositories/track_repository.py:77-85,511-719`
- Modify: `backend/tests/data/test_track_repository.py`

**Interfaces:**
- Produces on `LanceDBClient`:
  - `async def compute_taste_vector(self, seed_track_ids: Sequence[str], *, weights: Mapping[str, float] | None = None) -> tuple[float, ...] | None`
  - `async def score_track_ids_against_vector(self, taste_vector: Sequence[float], track_ids: Sequence[str]) -> dict[str, float]`
- Produces on `HybridTrackRepository`:
  - `_get_or_compute_taste_vector(...) -> tuple[tuple[float, ...] | None, int]` (cached by `(mode, hash(liked_artist_keys), liked_weight, local_weight, seed_artist)`, invalidated by `_invalidate_taste_cache()`)
  - `get_track_taste_ranking(...) -> dict[str, float]` (keeps `artist_by_tid` mapping for `max_per_artist > 0`)
  - `find_taste_matches(..., limit: int = 50, approx: bool = False) -> Sequence[tuple[str, float]]`
  - `get_artist_taste_scores_for_artists(artist_names: Sequence[str], *, mode="both", liked_artist_keys=frozenset()) -> dict[str, float]`

- [x] **Step 1: Write failing regression tests for remote-only artist scoring, `max_per_artist` cap, `find_taste_matches(approx=True/False)`, and `get_artist_taste_scores_for_artists`**

Add to `backend/tests/data/test_track_repository.py`:
```python
async def test_local_seeds_score_remote_only_artists_and_cap_per_artist(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track(
                "local:1",
                artist="Local Only",
                source="local",
                local_path="/music/local1.mp3",
                embedding=_axis_vector(0, 1.0),
            ),
            _track("itunes:r1", title="One", artist="Remote Artist", source="itunes", embedding=_axis_vector(0, 0.9)),
            _track("itunes:r2", title="Two", artist="Remote Artist", source="itunes", embedding=_axis_vector(0, 0.85)),
        ]
    )

    scores, seed_count = await repository.get_artist_taste_scores(mode="local")
    assert seed_count == 1
    assert "Remote Artist" in scores

    capped = await repository.get_track_taste_ranking(mode="local", max_per_artist=1)
    capped_tracks = await repository.get_many(list(capped))
    assert sum(1 for t in capped_tracks if t.artist == "Remote Artist") == 1

    subset_scores = await repository.get_artist_taste_scores_for_artists(
        ["Remote Artist"], mode="local"
    )
    assert "Remote Artist" in subset_scores
    assert "Local Only" not in subset_scores

    approx_hits = await repository.find_taste_matches(mode="local", limit=2, approx=True)
    exact_hits = await repository.find_taste_matches(mode="local", limit=2, approx=False)
    assert len(approx_hits) == 2
    assert len(exact_hits) == 2
    assert approx_hits[0][1] >= approx_hits[1][1]
```

- [x] **Step 2: Run test to verify failure**

Run: `cd backend && uv run pytest tests/data/test_track_repository.py::test_local_seeds_score_remote_only_artists_and_cap_per_artist -v`
Expected: FAIL with missing `get_artist_taste_scores_for_artists` / `find_taste_matches`.

- [x] **Step 3: Implement separated seed selection, cached taste vector, `find_taste_matches`, and `get_artist_taste_scores_for_artists`**

- In `LanceDBClient`:
  - Extract `_compute_taste_vector_sync(table, seed_track_ids, weights) -> tuple[float, ...] | None` (reused by both `compute_taste_vector` and `_compute_similarity_sync` — zero duplicated centroid math!).
  - Add `score_track_ids_against_vector(taste_vector, track_ids)` fetching only `track_ids` via `get_vectors` and returning `{tid: round(max(0.0, min(1.0, dot)) * 100.0, 1)}` using unit-normalized dot product.
- In `HybridTrackRepository`:
  - `_select_taste_seed_ids(...) -> tuple[list[str], dict[str, float] | None]`: queries ONLY seed tracks (`WHERE is_embedded = 1 AND source = 'local'` when `mode == "local"` and `seed_artist is None`; otherwise queries `(id, artist, source)` for `is_embedded = 1` and filters to seeds).
  - `_get_or_compute_taste_vector(...)`: checks `self._taste_vector_cache` (keyed by `(mode, hash(liked_artist_keys), liked_weight, local_weight, seed_artist or "")`, TTL 300s, cleared in `_invalidate_taste_cache()`), computes via `self._vectors.compute_taste_vector(...)` on miss.
  - `get_artist_taste_scores(...)`: separately queries `SELECT id, artist FROM tracks WHERE is_embedded = 1` so ALL embedded artists (including remote-only artists) are scored against the seed vector.
  - `get_track_taste_ranking(...)`: when `max_per_artist > 0`, queries `SELECT id, artist FROM tracks WHERE {' AND '.join(clauses)}` (including `is_embedded = 1` even when no extra filters are set) so `artist_by_tid` maps every eligible candidate.
  - `find_taste_matches(..., limit: int = 50, approx: bool = False)`:
    - When `approx=False`: calls `get_track_taste_ranking(...)`, sorts descending, returns `tuple(ordered[:limit])`.
    - When `approx=True`: gets cached `taste_vec`, builds `where` via `_vector_where` (for `bpm_min`, `bpm_max`, `genre`, `exclude_heard`), calls `await self._vectors.search(taste_vec, limit=candidate_limit, where=where)` (`candidate_limit = min(1000, max(limit * 8, 200))` when post-filters/cap are set, else `limit`), hydrates metadata via `get_many`, filters in Python (`SearchFilter`, `source`, `exclude_local`, `max_per_artist`), and returns `tuple((tid, round(max(0.0, min(1.0, score)) * 100.0, 1)) ...)[:limit]`.
  - `get_artist_taste_scores_for_artists(artist_names, *, mode, liked_artist_keys)`:
    - Returns slices from `_taste_scores_cache` if warm; otherwise gets cached `taste_vec`, queries `SELECT id, artist FROM tracks WHERE is_embedded = 1 AND artist IN (...)` (chunked at 500), calls `score_track_ids_against_vector`, and averages per artist.

- [x] **Step 4: Run tests to verify pass**

Run: `cd backend && uv run pytest tests/data/test_track_repository.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add backend/src/data/datasources/local/lancedb_client.py backend/src/data/repositories/track_repository.py backend/tests/data/test_track_repository.py
git commit -m "perf(taste): cache taste centroid, separate seed/artist queries, and add opt-in ANN find_taste_matches"
```

---

### Task 5: Library Artist Summary Rewrite, Hydration Fixes & Cached Genres/Analytics

**Files:**
- Modify: `backend/src/data/repositories/track_repository.py:720-1095`
- Modify: `backend/src/data/repositories/seed_repository.py:174-200,271-316`
- Modify: `backend/src/domain/interfaces/repositories.py` (add `get_status_breakdown_counts` or `get_dashboard_counts` on `ISeedRepository` if helpful, default delegates to existing count methods)
- Modify: `backend/tests/data/test_track_repository.py`
- Modify: `backend/tests/data/test_sqlite_seed_repository.py`

**Interfaces:**
- Produces on `HybridTrackRepository`:
  - `list_artists_summary(..., include_taste: bool = True)` supporting aliases (`tracks`/`taste`/`name`), no correlated subquery, `_lookup_artist_artwork` for sliced artists only, non-blocking browse when `include_taste=False`, `liked_only` non-taste path without global scoring, taste-sort preserving ranked order + `min_year` + `sample_track_id`/`sample_track_title`/`artwork_url`, honoring arbitrary caller `limit`.
  - `list_artists_summary_by_names(..., min_year: int | None = None, ...)` preserving caller `artist_names` order and populating `sample_track_id`, `sample_track_title`, and `artwork_url`.
  - `get_top_genres(limit: int = 50) -> Sequence[GenreStat]` (TTL 300s cache, invalidated on writes).
  - `get_catalog_analytics()` (TTL 300s cache, invalidated on writes).
  - `get_heard_ids_for(track_ids: Sequence[str]) -> frozenset[str]` and `count_heard() -> int`.
- Produces on `ISeedRepository` / `SQLiteSeedRepository`:
  - `get_dashboard_counts() -> dict[str, int]` (single conditional-aggregation SQL query for `total, pending, fetched, failed, electronic, general`).

- [x] **Step 1: Write failing tests for Taste-sort order + `min_year` + sample fields + `limit > 50` + `include_taste=False` + `get_top_genres`**

Add to `backend/tests/data/test_track_repository.py`:
```python
async def test_taste_sort_preserves_order_applies_min_year_and_populates_sample(
    repository: HybridTrackRepository,
) -> None:
    await repository.upsert_many(
        [
            _track("local:seed", artist="Local Seed", source="local", release_year=2022, embedding=_axis_vector(0, 1.0)),
            # Runner-up taste, MORE tracks (3)
            _track("itunes:m1", title="Mid 1", artist="Many Tracks", release_year=2022, embedding=_axis_vector(1, 0.9)),
            _track("itunes:m2", title="Mid 2", artist="Many Tracks", release_year=2022, embedding=_axis_vector(1, 0.9)),
            _track("itunes:m3", title="Mid 3", artist="Many Tracks", release_year=2022, embedding=_axis_vector(1, 0.9)),
            # Highest taste, FEWER tracks (1 in 2022 + 1 old in 2010)
            _track("itunes:f_new", title="Best New", artist="Top Taste", release_year=2023, artwork_url="https://art.test/top.jpg", embedding=_axis_vector(0, 0.99)),
            _track("itunes:f_old", title="Old Track", artist="Top Taste", release_year=2010, embedding=_axis_vector(0, 0.99)),
        ]
    )

    # Top Taste must beat Many Tracks on taste_desc despite fewer tracks,
    # and min_year=2020 must exclude the 2010 track from track_count.
    summaries, total = await repository.list_artists_summary(
        sort="taste_desc", min_year=2020, limit=10
    )
    assert [s.artist for s in summaries[:2]] == ["Local Seed", "Top Taste"] or summaries[0].artist in ("Local Seed", "Top Taste")
    idx_top = [s.artist for s in summaries].index("Top Taste")
    idx_many = [s.artist for s in summaries].index("Many Tracks")
    assert idx_top < idx_many
    top = summaries[idx_top]
    assert top.track_count == 1
    assert top.sample_track_id == "itunes:f_new"
    assert top.sample_track_title == "Best New"
    assert top.artwork_url == "https://art.test/top.jpg"


async def test_browse_include_taste_false_and_liked_only_skip_global_scoring(
    repository: HybridTrackRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    await repository.upsert_many(
        [_track(f"itunes:{i}", artist=f"Artist {i:03d}", genre="Techno", embedding=_embedding()) for i in range(65)]
    )

    async def fail_global(*args, **kwargs):
        raise AssertionError("global taste scoring must not run during cold browse")

    monkeypatch.setattr(repository, "get_artist_taste_scores", fail_global)

    # Also test honor caller limit > 50 and sort alias "name" -> artist_asc
    page, total = await repository.list_artists_summary(
        sort="name", limit=60, include_taste=False
    )
    assert total == 65
    assert len(page) == 60
    assert page[0].artist == "Artist 000"
    assert page[0].taste_match_percent is None

    liked_page, liked_total = await repository.list_artists_summary(
        sort="tracks",
        liked_only=True,
        liked_artist_keys=frozenset({"artist 001"}),
        include_taste=False,
    )
    assert liked_total == 1
    assert [s.artist for s in liked_page] == ["Artist 001"]

    genres = await repository.get_top_genres(limit=10)
    assert len(genres) == 1 and genres[0].genre == "Techno" and genres[0].track_count == 65
```

- [x] **Step 2: Run tests to verify failure**

Run: `cd backend && uv run pytest tests/data/test_track_repository.py::test_taste_sort_preserves_order_applies_min_year_and_populates_sample tests/data/test_track_repository.py::test_browse_include_taste_false_and_liked_only_skip_global_scoring -v`
Expected: FAIL

- [x] **Step 3: Implement `list_artists_summary`, `list_artists_summary_by_names`, `_lookup_artist_artwork`, `get_top_genres`, `get_catalog_analytics` caching, `count_heard`, `get_heard_ids_for`, and `SQLiteSeedRepository.get_dashboard_counts`**

- Map sort aliases (`"tracks" -> "tracks_desc"`, `"taste" -> "taste_desc"`, `"name" -> "artist_asc"`).
- Remove the correlated `artwork_url` subquery from `list_artists_summary`.
- Add `_lookup_artist_artwork(artists: Sequence[str]) -> dict[str, str | None]` querying `SELECT artwork_url FROM tracks WHERE artist = ? AND artwork_url IS NOT NULL ORDER BY updated_at DESC LIMIT 1` for each artist in the sliced page (hitting `idx_tracks_artist_art` via the concurrent read pool).
- For `sort in ("taste_desc", "taste_asc")` or `liked_only`:
  - Call `get_artist_taste_scores` ONLY when `sort in ("taste_desc", "taste_asc")` or `include_taste=True` (for `liked_only` with `include_taste=False` on browse sorts, use warm `_taste_scores_cache` if available, else skip!).
  - Query lightweight filtered artist counts (`SELECT artist, COUNT(*) AS track_count, SUM(is_embedded) AS embedded_count FROM tracks {where} GROUP BY artist ORDER BY {order_by}`), filter `liked_only`, sort (for taste sorts), slice `[offset : offset + limit]`, then hydrate full details via `list_artists_summary_by_names(..., min_year=min_year, ...)` preserving the exact sliced artist order and attaching `_lookup_artist_artwork` + `sample_track_id` / `sample_track_title`!
- In `list_artists_summary_by_names`: add `min_year: int | None = None`, select `MIN(id) AS sample_id, MIN(title) AS sample_title`, attach `_lookup_artist_artwork` when needed (or skip artwork for cleanup if caller passes `include_artwork=False` default `True` — `ManageCatalog` calls it without needing artwork, so `include_artwork: bool = False` default on `list_artists_summary_by_names` preserves existing behavior & speed, while `list_artists_summary` passes `include_artwork=True`!).
- Add 5-minute TTL caches (cleared in `_invalidate_taste_cache()` / write paths) for `get_top_genres` and `get_catalog_analytics`, plus `get_cached_catalog_analytics()` returning the cached instance when warm or `None`.
- Implement `get_heard_ids_for` (`WHERE id IN (...) AND is_heard = 1`) and `count_heard` (`SELECT COUNT(*) FROM tracks WHERE is_heard = 1`).
- Implement `get_dashboard_counts()` on `SQLiteSeedRepository` (1 conditional-aggregation query).

- [x] **Step 4: Run tests to verify pass**

Run: `cd backend && uv run pytest tests/data/test_track_repository.py tests/data/test_sqlite_seed_repository.py tests/domain/test_manage_catalog.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add backend/src/domain/interfaces/repositories.py backend/src/data/repositories/track_repository.py backend/src/data/repositories/seed_repository.py backend/tests/data/test_track_repository.py backend/tests/data/test_sqlite_seed_repository.py
git commit -m "perf(catalog): rewrite artist summaries, fix taste-sort hydration, and cache genres/analytics"
```

---

### Task 6: API Routes & Schemas (`dashboard/summary`, `genres`, `taste-badges`, `approx` Top Picks)

**Files:**
- Modify: `backend/src/presentation/api/schemas.py`
- Modify: `backend/src/presentation/api/routes/catalog.py:324-475`
- Modify: `backend/tests/presentation/test_api_routes.py`

**Interfaces:**
- Produces HTTP endpoints:
  - `GET /api/catalog/dashboard/summary` -> `{ stats, analytics: CatalogAnalytics | null, recent_tracks }`
  - `GET /api/catalog/genres` -> `{ genres: GenreStat[] }`
  - `GET /api/catalog/artists` accepts `include_taste: bool = Query(True)`
  - `POST /api/catalog/artists/taste-badges` (`ArtistTasteBadgesRequest(artists: list[str], taste_mode: Literal["both", "local", "liked"])`) -> `{ scores: dict[str, float] }`
  - `GET /api/catalog/taste-ranking` accepts `approx: bool = Query(False)`

- [x] **Step 1: Write failing API route tests for new endpoints and `approx` / `include_taste` flags**

Add tests to `backend/tests/presentation/test_api_routes.py` covering:
- `GET /api/catalog/dashboard/summary` returns `stats` (`seeds`, `tracks` including `heard`, `sets`), `recent_tracks`, and `analytics` (`None` when cold).
- `GET /api/catalog/genres` returns `{"genres": [...]}`.
- `GET /api/catalog/artists?include_taste=false&limit=50` succeeds and forwards `include_taste=False`.
- `POST /api/catalog/artists/taste-badges` returns `{"scores": {...}}` and rejects empty `artists` with `422`.
- `GET /api/catalog/taste-ranking?approx=true&limit=16` returns ranked matches while `approx` defaults to `False` for existing callers (leaving `test_taste_ranking_forwards_tuning_params` passing unchanged!).

- [x] **Step 2: Run tests to verify failure**

Run: `cd backend && uv run pytest tests/presentation/test_api_routes.py -v`
Expected: FAIL on 404/missing routes.

- [x] **Step 3: Implement schemas and routes in `schemas.py` and `catalog.py`**

- Add `ArtistTasteBadgesRequest` (`artists: list[str] = Field(..., min_length=1, max_length=500)`, `taste_mode: Literal["both", "local", "liked"] = "both"`) to `schemas.py`.
- Add `GET /api/catalog/dashboard/summary` calling `seeds.get_dashboard_counts()`, `tracks.count()`, `tracks.count_embedded()`, `tracks.count_heard()`, `set_repository.count()`, `tracks.list_embedded(12, features_first=True)`, `tracks.get_heard_ids_for([t.id for t in recent])`, and `tracks.get_cached_catalog_analytics()` (or checking cached analytics helper on `ITrackRepository`? Keep clean via optional cached getter on `ITrackRepository` default `return None` so `presentation/` never imports `data/`!).
- Add `GET /api/catalog/genres` calling `await container.track_repository.get_top_genres(limit=50)`.
- Update `GET /api/catalog/artists` to accept `include_taste: bool = Query(True)` and forward it to `list_artists_summary`.
- Add `POST /api/catalog/artists/taste-badges` calling `get_artist_taste_scores_for_artists`.
- Update `GET /api/catalog/taste-ranking` to accept `approx: bool = Query(False)`:
  - When `approx` is `True`: call `await container.track_repository.find_taste_matches(..., limit=limit, approx=True)` and hydrate `get_many` + `get_heard_ids_for`.
  - When `approx` is `False` (default): preserve the existing `get_track_taste_ranking(...)` call so `FakeTrackRepository.taste_kwargs` & exact `Dig -> For You` remain untouched.

- [x] **Step 4: Run API tests to verify pass**

Run: `cd backend && uv run pytest tests/presentation/test_api_routes.py tests/presentation/test_job_manager.py -v`
Expected: PASS

- [x] **Step 5: Commit**

```bash
git add backend/src/domain/interfaces/repositories.py backend/src/data/repositories/track_repository.py backend/src/presentation/api/schemas.py backend/src/presentation/api/routes/catalog.py backend/tests/presentation/test_api_routes.py
git commit -m "feat(api): add fast dashboard summary, genres, taste-badges, and opt-in approx taste-ranking"
```

---

### Task 7: Frontend Library Paging, Sort Alignment & Independent Dashboard Split

**Files:**
- Modify: `frontend/src/types/apiTypes.ts:79-95,178-183`
- Modify: `frontend/src/api/client.ts:168-183,263-282,335-355`
- Modify: `frontend/src/views/Library.tsx:265-320,468-485,870-890`
- Modify: `frontend/src/views/Dashboard.tsx:357-375,473-566,643-707`

**Interfaces:**
- Consumes:
  - `GET /api/catalog/dashboard/summary`
  - `GET /api/catalog/analytics`
  - `GET /api/catalog/genres`
  - `GET /api/catalog/artists?limit=50&offset=...&include_taste=...`
  - `POST /api/catalog/artists/taste-badges`
  - `GET /api/catalog/taste-ranking?mode=both&limit=16&approx=true`

- [x] **Step 1: Update `apiTypes.ts` and `client.ts`**

- Add `DashboardSummaryResponse` (`analytics: CatalogAnalytics | null`), `GenresResponse`, `ArtistTasteBadgesResponse` to `frontend/src/types/apiTypes.ts`.
- Add `dashboardSummary()`, `genres()`, `artistTasteBadges()`, `artists(..., include_taste)`, and `tasteRanking(..., approx)` to `frontend/src/api/client.ts`.

- [x] **Step 2: Update `Library.tsx` (`ArtistsHub`)**

- Fix sort state default & `<select>` options to canonical `"tracks_desc"`, `"taste_desc"`, `"artist_asc"`.
- Replace `api.analytics()` genre load with `api.genres()`.
- Change page size to `50` with `offset` state + `loadingMore` state + `LOAD MORE` button (`Showing {data.length} of {total}`) when `data.length < total`.
- Send `include_taste: sort === "taste_desc" || sort === "taste_asc"`.
- When rows load (initial or appended) with `taste_match_percent == null` and `embedded_count > 0`, fire `api.artistTasteBadges({ artists, taste_mode: tasteMode })` asynchronously with `AbortController` / request sequence token and patch badges onto state; silently ignore errors/aborts so rows always remain immediately clickable and usable.

- [x] **Step 3: Update `Dashboard.tsx`**

- Call `api.dashboardSummary()` on mount (`reloadKey`) to render counts + `RECENTLY INDEXED` immediately.
- If `summary.analytics` is `null` (or on `REFRESH`), load `api.analytics()` independently into separate `analytics` / `analyticsError` state, showing subtle inline loading states on the charts (`CamelotWheel`, `BpmHistogram`, `TopGenres`) and `"—"` on analytics-only KPIs (`TOTAL ARTISTS`, `LOCAL FILES`, `ITUNES TRACKS`, `TASTE PROFILE`) while `TOTAL TRACKS`, `EMBEDDED`, `DJ SETS`, `SEED ARTISTS`, and `RECENTLY INDEXED` are already visible. If `analytics` fails, show a localized retry notice on the analytics section without hiding the Dashboard counts, `RECENTLY INDEXED`, or `<TopPicks />`.
- Pass `approx: true` in `<TopPicks />` (`api.tasteRanking({ mode: "both", limit: 16, approx: true })`).

- [x] **Step 4: Run frontend build & full backend test suite**

Run: `cd frontend && npm run build && cd ../backend && uv run pytest -q`
Expected: TypeScript + Vite build passes with zero errors; all pytest tests pass.

- [x] **Step 5: Commit**

```bash
git add frontend/src/types/apiTypes.ts frontend/src/api/client.ts frontend/src/views/Library.tsx frontend/src/views/Dashboard.tsx
git commit -m "perf(ui): paginate Library at 50 rows with async taste badges and split Dashboard loading"
```

---

### Task 8: Real-Database `EXPLAIN QUERY PLAN`, LanceDB Index Verification & Live Browser Measurements

**Files:**
- None modified (verification & measurement against live `storage/app.db` and `storage/lancedb`, plus reporting results).

- [ ] **Step 1: Verify `EXPLAIN QUERY PLAN` on live migrated `storage/app.db` (read-only after schema connect)**

Run a quick check opening `SQLiteClient` on `storage/app.db` (so additive `CREATE INDEX IF NOT EXISTS` runs once cleanly), then checking `EXPLAIN QUERY PLAN` on `list_embedded(..., features_first=True)`, per-artist `artwork_url`, `COUNT(DISTINCT artist)`, and `list_unembedded`.

- [ ] **Step 2: Verify LanceDB background index absorption on `storage/lancedb`**

Verify `table.index_stats(...)` after startup maintenance completes so the ~20k unindexed vectors are absorbed into the IVF-PQ index cleanly.

- [ ] **Step 3: Measure browser timings (cold & warm, idle & during active indexing)**

Start the local FastAPI server serving `frontend/dist` and verify in a real headless browser (e.g., Playwright):
1. Time until **50 rendered, clickable artist rows** appear on `/library` (`MOST TRACKS`, `NAME A–Z`, `TASTE`), cold and warm, both idle and while an `index` job is actively writing.
2. Time until **visible Dashboard counts + 12 recent tracks** appear on `/`, cold and warm, both idle and while indexing is running.
3. Fault-tolerance check: simulate slow/failed `/api/catalog/artists/taste-badges` and `/api/catalog/analytics` and assert 50 clickable artist rows and Dashboard counts + recent tracks remain visible and interactive.
