"""Tests for LanceDBClient deferred maintenance, off-loop optimize, and wiring."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from container import Container, Settings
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

    async def slow_maintain(
        *, min_unindexed: int = 2000, index_threshold: int = 10_000
    ) -> bool:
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


def _isolated_settings(isolated_root: Path) -> Settings:
    storage_dir = (isolated_root / "storage").resolve()
    return Settings.from_env(isolated_root).replace(
        storage_dir=storage_dir,
        sqlite_path=(storage_dir / "app.db").resolve(),
        lancedb_path=(storage_dir / "lancedb").resolve(),
        set_cache_dir=(storage_dir / "cache").resolve(),
        download_dir=(storage_dir / "downloads").resolve(),
        playwright_storage_dir=(storage_dir / "playwright_amdl").resolve(),
    )


async def test_set_vectors_keeps_auto_index_on_upsert_true_and_fetch_artist_is_wired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    inherited_dir = tmp_path / "inherited_should_not_touch"
    isolated_root = tmp_path / "isolated_run"
    monkeypatch.setenv("STORAGE_DIR", str(inherited_dir))
    monkeypatch.setenv("SQLITE_PATH", str(inherited_dir / "app.db"))
    monkeypatch.setenv("LANCEDB_PATH", str(inherited_dir / "lancedb"))
    monkeypatch.setenv("SET_CACHE_DIR", str(inherited_dir / "cache"))
    monkeypatch.setenv("DOWNLOAD_DIR", str(inherited_dir / "downloads"))
    monkeypatch.setenv("PLAYWRIGHT_STORAGE_DIR", str(inherited_dir / "playwright_amdl"))

    base = _isolated_settings(isolated_root)
    container = Container(base)
    await container.start()
    try:
        assert container.settings.storage_dir.is_relative_to(isolated_root.resolve())
        assert container.settings.sqlite_path.is_relative_to(isolated_root.resolve())
        assert container.settings.lancedb_path.is_relative_to(isolated_root.resolve())
        assert container.vectors is not None
        assert container.set_vectors is not None
        assert container.vectors._auto_index_on_upsert is False
        assert container.set_vectors._auto_index_on_upsert is True
        assert container.fetch_artist_tracks is not None
        assert container.index_catalog is not None
        assert container.fetch_artist_tracks._index_catalog is not container.index_catalog
        assert container.fetch_artist_tracks._index_catalog._inner is container.index_catalog

        from domain.entities.track import Track
        from domain.use_cases.index_catalog import IndexResult

        fake_track = Track(id="itunes:99", title="Track 99", artist="Enrico", source="itunes")
        with (
            patch.object(
                container.itunes_provider,
                "list_artist_tracks",
                return_value=[fake_track],
            ),
            patch.object(
                container.index_catalog,
                "execute",
                return_value=IndexResult(processed=1, failed=0, embedded_total=1),
            ) as mocked_index,
        ):
            res = await container.fetch_artist_tracks.execute(
                "Enrico", tracks_limit=5, auto_index=True
            )
        assert res.tracks_indexed == 1
        mocked_index.assert_awaited_once()
        assert await container.track_repository.get_by_id("itunes:99") is not None
        assert not inherited_dir.exists()
    finally:
        await container.close()


async def test_get_vectors_raises_on_corrupt_read_instead_of_returning_partial(
    tmp_path: Path,
) -> None:
    client = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await client.connect()
    try:
        await client.upsert_many([{"id": "t:1", "vector": [0.1] * 8}])
        orig_table = client._table
        assert orig_table is not None

        class CorruptDataset:
            def to_table(self, **_kwargs):  # type: ignore[no-untyped-def]
                raise OSError("lance fragment read error")

        orig_to_lance = orig_table.to_lance
        orig_table.to_lance = lambda: CorruptDataset()  # type: ignore[method-assign]
        try:
            with pytest.raises(OSError, match="lance fragment read error"):
                await client.get_vectors(["t:1"])
        finally:
            orig_table.to_lance = orig_to_lance  # type: ignore[method-assign]
    finally:
        await client.close()


async def test_container_startup_supports_default_and_large_manual_muq_batches_unclamped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full Container startup handles default MUQ_MULAN_BATCH_SIZE=8 (keeping DJ-set batch int)
    and large manual worker/window/concurrency overrides without silent clamping."""
    iso_auto = tmp_path / "auto_root"
    monkeypatch.setenv("STORAGE_DIR", str(iso_auto / "storage"))
    monkeypatch.setenv("SQLITE_PATH", str(iso_auto / "storage" / "app.db"))
    monkeypatch.setenv("LANCEDB_PATH", str(iso_auto / "storage" / "lancedb"))
    monkeypatch.delenv("MUQ_MULAN_BATCH_SIZE", raising=False)
    monkeypatch.delenv("ANALYSIS_MAX_WORKERS", raising=False)
    monkeypatch.delenv("PREVIEW_CONCURRENCY", raising=False)
    monkeypatch.delenv("INDEX_TRACK_BATCH_SIZE", raising=False)

    s_auto = Settings.from_env(iso_auto)
    assert s_auto.muq_mulan_batch_size == 8
    assert s_auto.cpu_workers == 6
    assert s_auto.preview_concurrency == 16
    assert s_auto.track_batch_size == 16

    c_auto = Container(_isolated_settings(iso_auto))
    await c_auto.start()
    try:
        assert (
            c_auto.muq_mulan_embedder is not None
            and c_auto.muq_mulan_embedder.batch_size == 8
        )
        assert c_auto.analyze_dj_set is not None
        assert isinstance(c_auto.analyze_dj_set._embed_batch_size, int)
        assert c_auto.analyze_dj_set._embed_batch_size == 8
        assert c_auto.index_catalog is not None
        assert c_auto.index_catalog._cpu_workers == 6
        assert c_auto.index_catalog._decode_workers == 16
    finally:
        await c_auto.close()

    iso_manual = tmp_path / "manual_root"
    monkeypatch.setenv("MUQ_MULAN_BATCH_SIZE", "72")
    monkeypatch.setenv("ANALYSIS_MAX_WORKERS", "8")
    monkeypatch.setenv("PREVIEW_CONCURRENCY", "20")
    monkeypatch.setenv("INDEX_TRACK_BATCH_SIZE", "24")

    s_manual = Settings.from_env(iso_manual)
    assert s_manual.muq_mulan_batch_size == 72
    assert s_manual.cpu_workers == 8
    assert s_manual.preview_concurrency == 20
    assert s_manual.track_batch_size == 24

    c_manual = Container(_isolated_settings(iso_manual))
    await c_manual.start()
    try:
        assert (
            c_manual.muq_mulan_embedder is not None
            and c_manual.muq_mulan_embedder.batch_size == 72
        )
        assert c_manual.audio_decoder is not None and c_manual.audio_decoder.download_concurrency == 20
        assert c_manual.analyze_dj_set is not None and c_manual.analyze_dj_set._embed_batch_size == 16
        assert c_manual.index_catalog is not None
        assert c_manual.index_catalog._cpu_workers == 8
        assert c_manual.index_catalog._decode_workers == 20
    finally:
        await c_manual.close()


async def test_taste_vector_and_score_track_ids_stream_bounded_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rng = np.random.default_rng(7)
    client = LanceDBClient(
        tmp_path / "lancedb",
        vector_dimension=16,
        auto_index_on_upsert=False,
    )
    await client.connect()
    try:
        raw_vecs = rng.normal(size=(23, 16)).astype(np.float32)
        rows = [
            {"id": f"t:{i}", "vector": raw_vecs[i].astype(np.float16).tolist()}
            for i in range(23)
        ]
        await client.upsert_many(rows)
        weights = {f"t:{i}": (2.0 if i % 2 == 0 else 0.5) for i in range(23)}

        async def fail_get_vectors(*args, **kwargs):
            raise AssertionError("score_track_ids_against_vector must not accumulate via get_vectors")

        monkeypatch.setattr(client, "get_vectors", fail_get_vectors)

        seen_batch_rows: list[int] = []
        orig_table = await client._ensure_table()
        orig_to_lance = orig_table.to_lance

        class _CountingLanceProxy:
            def __init__(self, inner) -> None:
                self._inner = inner

            def to_table(self, *args, **kwargs):
                tbl = self._inner.to_table(*args, **kwargs)
                seen_batch_rows.append(tbl.num_rows)
                return tbl

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

        monkeypatch.setattr(
            orig_table, "to_lance", lambda: _CountingLanceProxy(orig_to_lance())
        )

        centroid = await client.compute_taste_vector(
            [f"t:{i}" for i in range(23)], weights=weights, batch_size=5
        )
        assert centroid is not None
        assert len(seen_batch_rows) == 5 and max(seen_batch_rows) <= 5
        seen_batch_rows.clear()

        # Reference weighted average using exact stored float16 vectors
        expected_arr = np.asarray(
            [r["vector"] for r in rows], dtype=np.float64
        )
        expected_w = np.asarray([weights[f"t:{i}"] for i in range(23)], dtype=np.float64)
        expected_mean = np.average(expected_arr, axis=0, weights=expected_w).astype(np.float32)
        expected_unit = expected_mean / float(np.linalg.norm(expected_mean))
        assert np.allclose(np.asarray(centroid, dtype=np.float32), expected_unit, atol=1e-5)

        scores = await client.score_track_ids_against_vector(
            centroid, [f"t:{i}" for i in range(23)], batch_size=5
        )
        assert len(seen_batch_rows) == 5 and max(seen_batch_rows) <= 5
        assert len(scores) == 23
        for r in rows:
            v = np.asarray(r["vector"], dtype=np.float32)
            dot = float(np.dot(v / float(np.linalg.norm(v)), np.asarray(centroid, dtype=np.float32)))
            assert scores[r["id"]] == round(max(0.0, min(1.0, dot)) * 100.0, 1)
    finally:
        await client.close()


async def test_ensure_index_up_to_date_optimizes_unindexed_rows(
    tmp_path: Path,
) -> None:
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


async def test_index_maintenance_runs_off_event_loop(tmp_path: Path) -> None:
    client = LanceDBClient(
        tmp_path / "lancedb",
        vector_dimension=64,
        auto_index_on_upsert=False,
    )
    await client.connect()
    try:
        initial = [
            {"id": f"t:{i}", "vector": np.random.randn(64).astype(np.float16).tolist()}
            for i in range(300)
        ]
        await client.upsert_many(initial)
        await client.ensure_index_up_to_date(
            min_unindexed=10, index_threshold=100, wait=True
        )
        more = [
            {
                "id": f"t:{300 + i}",
                "vector": np.random.randn(64).astype(np.float16).tolist(),
            }
            for i in range(50)
        ]
        await client.upsert_many(more)

        table = await client._ensure_table()
        orig_optimize = table.optimize

        def slow_sync_optimize(*args, **kwargs):
            time.sleep(0.25)
            return orig_optimize(*args, **kwargs)

        with patch.object(table, "optimize", side_effect=slow_sync_optimize):
            task = client.schedule_index_maintenance(
                min_unindexed=10, index_threshold=100
            )
            assert task is not None
            ticks = 0
            while not task.done():
                await asyncio.sleep(0.02)
                ticks += 1
            assert ticks >= 4, f"event loop was blocked during optimize (ticks={ticks})"
            assert await task is True
    finally:
        await client.close()


async def test_ensure_index_rebuilds_when_table_grows_3x(tmp_path: Path) -> None:
    client = LanceDBClient(
        tmp_path / "lancedb",
        vector_dimension=64,
        auto_index_on_upsert=False,
    )
    await client.connect()
    try:
        await client.upsert_many(
            [
                {"id": f"a:{i}", "vector": np.random.randn(64).astype(np.float16).tolist()}
                for i in range(100)
            ]
        )
        await client.ensure_index_up_to_date(min_unindexed=10, index_threshold=50, wait=True)
        await client.upsert_many(
            [
                {"id": f"b:{i}", "vector": np.random.randn(64).astype(np.float16).tolist()}
                for i in range(300)
            ]
        )
        assert await client.ensure_index_up_to_date(min_unindexed=10, index_threshold=50, wait=True)
        table = await client._ensure_table()
        indices = list(table.list_indices())
        stats = table.index_stats(indices[0].name)
        assert stats is not None
        assert stats.num_unindexed_rows == 0
        assert stats.num_indexed_rows == 400
    finally:
        await client.close()
        assert client._table is None
        assert client._db is None


def test_vector_column_to_numpy_handles_nulls_slices_and_chunks() -> None:
    import pyarrow as pa

    from data.datasources.local.lancedb_client import _vector_column_to_numpy

    fsl_type = pa.list_(pa.float16(), 4)

    # (a) Plain array
    plain = pa.array([[1.0, 2.0, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0]], type=fsl_type)
    mat, mask = _vector_column_to_numpy(plain, 4)
    assert mat.dtype == np.float32
    assert mask.tolist() == [True, True]
    assert np.array_equal(
        mat,
        np.array([[1.0, 2.0, 3.0, 4.0], [5.0, 6.0, 7.0, 8.0]], dtype=np.float32),
    )

    # (b) Array with a null entry
    with_null = pa.array(
        [[1.0, 0.0, 0.0, 0.0], None, [0.0, 2.0, 0.0, 0.0]], type=fsl_type
    )
    mat_n, mask_n = _vector_column_to_numpy(with_null, 4)
    assert mat_n.dtype == np.float32
    assert mask_n.tolist() == [True, False, True]
    assert np.array_equal(
        mat_n,
        np.array([[1.0, 0.0, 0.0, 0.0], [0.0, 2.0, 0.0, 0.0]], dtype=np.float32),
    )

    # (c) Sliced array with non-zero offset
    sliced = with_null.slice(1, 2)
    mat_s, mask_s = _vector_column_to_numpy(sliced, 4)
    assert mat_s.dtype == np.float32
    assert mask_s.tolist() == [False, True]
    assert np.array_equal(mat_s, np.array([[0.0, 2.0, 0.0, 0.0]], dtype=np.float32))

    # (d) ChunkedArray of two chunks (with slice and null across chunks)
    chunked = pa.chunked_array([plain, sliced], type=fsl_type)
    mat_c, mask_c = _vector_column_to_numpy(chunked, 4)
    assert mat_c.dtype == np.float32
    assert mask_c.tolist() == [True, True, False, True]
    assert np.array_equal(
        mat_c,
        np.array(
            [
                [1.0, 2.0, 3.0, 4.0],
                [5.0, 6.0, 7.0, 8.0],
                [0.0, 2.0, 0.0, 0.0],
            ],
            dtype=np.float32,
        ),
    )


async def test_scan_functions_match_reference_list_conversion(tmp_path: Path) -> None:
    rng = np.random.default_rng(7)
    dim = 8
    n_rows = 200
    client = LanceDBClient(tmp_path / "lancedb", vector_dimension=dim)
    await client.connect()
    try:
        rows = [
            {
                "id": f"t:{i}",
                "vector": rng.normal(size=(dim,)).astype(np.float16).tolist(),
            }
            for i in range(n_rows)
        ]
        # Include an all-zero vector to exercise zero-norm handling too
        rows[5]["vector"] = [0.0] * dim
        await client.upsert_many(rows)

        table = await client._ensure_table()
        lance_ds = table.to_lance()
        query = rng.normal(size=(dim,)).astype(np.float32)
        query /= np.linalg.norm(query)
        seeds = ["t:0", "t:1", "t:5", "t:10", "t:50"]
        weights = {"t:0": 2.0, "t:1": 0.5}
        target_ids = [f"t:{i}" for i in range(0, n_rows, 3)]

        # Reference list-based implementations
        def ref_taste_vec() -> np.ndarray | None:
            w_sum = np.zeros(dim, dtype=np.float64)
            u_sum = np.zeros(dim, dtype=np.float64)
            t_w = 0.0
            seen = 0
            quoted = ", ".join(client._quote(tid) for tid in seeds)
            st = lance_ds.to_table(filter=f"id IN ({quoted})", columns=["id", "vector"])
            vecs = []
            ws = []
            for tid, vec in zip(
                st.column("id").to_pylist(), st.column("vector").to_pylist(), strict=False
            ):
                if vec is None:
                    continue
                vecs.append(vec)
                ws.append(float(weights.get(str(tid), 1.0)))
            arr = np.asarray(vecs, dtype=np.float64)
            bw = np.asarray(ws, dtype=np.float64)
            u_sum += np.sum(arr, axis=0)
            w_sum += np.dot(bw, arr)
            t_w += float(np.sum(bw))
            seen += len(vecs)
            mean_v = (w_sum / t_w).astype(np.float32)
            return mean_v / float(np.linalg.norm(mean_v))

        def ref_scan_sim(q_vec: np.ndarray) -> dict[str, float]:
            out: dict[str, float] = {}
            for rb in lance_ds.scanner(columns=["id", "vector"], batch_size=64).to_batches():
                ids = rb.column("id").to_pylist()
                raw = rb.column("vector").to_pylist()
                arr = np.array(raw, dtype=np.float32)
                norms = np.linalg.norm(arr, axis=1, keepdims=True)
                norms[norms <= 1e-9] = 1.0
                dots = np.dot(arr / norms, q_vec)
                for tid, d in zip(ids, dots, strict=False):
                    out[str(tid)] = round(float(max(0.0, min(1.0, d))) * 100.0, 1)
            return out

        def ref_score_ids(q_vec: np.ndarray) -> dict[str, float]:
            quoted = ", ".join(client._quote(tid) for tid in target_ids)
            st = lance_ds.to_table(filter=f"id IN ({quoted})", columns=["id", "vector"])
            v_ids, v_vecs = [], []
            for tid, vec in zip(
                st.column("id").to_pylist(), st.column("vector").to_pylist(), strict=False
            ):
                if vec is not None:
                    v_ids.append(str(tid))
                    v_vecs.append(vec)
            arr = np.asarray(v_vecs, dtype=np.float32)
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            nz = norms[:, 0] > 1e-9
            kept = [tid for tid, k in zip(v_ids, nz, strict=False) if k]
            dots = np.dot(arr[nz] / norms[nz], q_vec)
            return {
                tid: round(float(max(0.0, min(1.0, d))) * 100.0, 1)
                for tid, d in zip(kept, dots, strict=False)
            }

        def ref_get_vecs() -> dict[str, tuple[float, ...]]:
            quoted = ", ".join(client._quote(tid) for tid in target_ids)
            st = lance_ds.to_table(filter=f"id IN ({quoted})", columns=["id", "vector"])
            return {
                str(r["id"]): tuple(float(v) for v in r["vector"])
                for r in st.to_pylist()
                if r.get("vector") is not None
            }

        got_taste = await client.compute_taste_vector(seeds, weights=weights)
        exp_taste = ref_taste_vec()
        assert got_taste is not None and exp_taste is not None
        assert np.array_equal(np.asarray(got_taste, dtype=np.float32), exp_taste)

        got_scan = await client.compute_similarity_to_vector(query.tolist(), batch_size=64)
        assert got_scan == ref_scan_sim(query)

        got_scored = await client.score_track_ids_against_vector(query.tolist(), target_ids)
        assert got_scored == ref_score_ids(query)

        got_vecs = await client.get_vectors(target_ids)
        assert got_vecs == ref_get_vecs()
    finally:
        await client.close()


def test_rerank_orders_candidates_by_exact_cosine() -> None:
    from data.datasources.local.lancedb_client import _rerank_candidates

    query = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32)
    # Deliberately out of order: t:low, t:mid, t:high
    ids = ["t:low", "t:mid", "t:high"]
    mat = np.array(
        [
            [0.1, 0.9, 0.0, 0.0],
            [0.6, 0.8, 0.0, 0.0],
            [1.0, 0.0, 0.0, 0.0],
        ],
        dtype=np.float32,
    )
    matches = _rerank_candidates(ids, mat, query, limit=2)
    assert [m.track_id for m in matches] == ["t:high", "t:mid"]
    assert matches[0].similarity == pytest.approx(1.0, abs=1e-6)
    assert matches[1].similarity == pytest.approx(0.6, abs=1e-6)


def test_rerank_skips_null_and_non_finite_rows() -> None:
    import pyarrow as pa

    from data.datasources.local.lancedb_client import (
        _rerank_candidates,
        _vector_column_to_numpy,
    )

    fsl_type = pa.list_(pa.float16(), 4)
    col = pa.array(
        [
            None,
            [0.0, 0.0, 0.0, 0.0],
            [1.0, 0.0, 0.0, 0.0],
        ],
        type=fsl_type,
    )
    raw_ids = ["t:null", "t:zero", "t:valid"]
    mat, mask = _vector_column_to_numpy(col, 4)
    valid_ids = [tid for tid, ok in zip(raw_ids, mask, strict=False) if ok]
    matches = _rerank_candidates(valid_ids, mat, np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32), limit=10)
    assert [m.track_id for m in matches] == ["t:valid"]

    # Also verify non-finite (NaN / Inf) rows in matrix are skipped
    bad_mat = np.array([[np.nan, 0.0, 0.0, 0.0], [1.0, 0.0, 0.0, 0.0]], dtype=np.float32)
    matches2 = _rerank_candidates(["t:nan", "t:ok"], bad_mat, np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32), limit=10)
    assert [m.track_id for m in matches2] == ["t:ok"]


async def test_search_overfetches_then_returns_at_most_limit(tmp_path: Path) -> None:
    from data.datasources.local.lancedb_client import (
        RERANK_MAX_CANDIDATES,
        RERANK_MIN_EXTRA,
        RERANK_OVERFETCH,
    )

    rng = np.random.default_rng(11)
    client = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await client.connect()
    try:
        rows = [
            {"id": f"t:{i}", "vector": rng.normal(size=(8,)).astype(np.float16).tolist()}
            for i in range(120)
        ]
        await client.upsert_many(rows)
        table = await client._ensure_table()

        recorded_limits: list[int] = []
        orig_search = table.search

        def wrapped_search(*args, **kwargs):
            q = orig_search(*args, **kwargs)
            orig_limit = q.limit

            def wrapped_limit(n: int):
                recorded_limits.append(n)
                return orig_limit(n)

            q.limit = wrapped_limit
            return q

        with patch.object(table, "search", side_effect=wrapped_search):
            res_small = await client.search(rows[0]["vector"], limit=10)
            res_med = await client.search(rows[0]["vector"], limit=40)

        assert len(res_small) == 10
        assert len(res_med) == 40
        assert recorded_limits == [
            min(max(10 * RERANK_OVERFETCH, 10 + RERANK_MIN_EXTRA), RERANK_MAX_CANDIDATES),
            min(max(40 * RERANK_OVERFETCH, 40 + RERANK_MIN_EXTRA), RERANK_MAX_CANDIDATES),
        ]
        assert recorded_limits == [60, 120]
    finally:
        await client.close()


async def test_search_similarity_is_exact_cosine(tmp_path: Path) -> None:
    rng = np.random.default_rng(12)
    client = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await client.connect()
    try:
        vecs = rng.normal(size=(30, 8)).astype(np.float16)
        rows = [{"id": f"t:{i}", "vector": vecs[i].tolist()} for i in range(30)]
        await client.upsert_many(rows)

        q = rng.normal(size=(8,)).astype(np.float32)
        matches = await client.search(q.tolist(), limit=15)
        assert len(matches) == 15

        q_unit = q / np.linalg.norm(q)
        sims = [m.similarity for m in matches]
        assert sims == sorted(sims, reverse=True)
        for m in matches:
            idx = int(m.track_id.split(":")[1])
            v = vecs[idx].astype(np.float32)
            expected = float(np.dot(v / np.linalg.norm(v), q_unit))
            assert m.similarity == pytest.approx(expected, abs=1e-5)
    finally:
        await client.close()


async def test_search_where_filter_still_applies(tmp_path: Path) -> None:
    rng = np.random.default_rng(13)
    client = LanceDBClient(tmp_path / "lancedb", vector_dimension=8)
    await client.connect()
    try:
        rows = [
            {
                "id": f"t:{i}",
                "bpm": 120.0 + i,
                "vector": rng.normal(size=(8,)).astype(np.float16).tolist(),
            }
            for i in range(20)
        ]
        await client.upsert_many(rows)
        matches = await client.search(rows[0]["vector"], limit=10, where="bpm >= 130")
        assert len(matches) == 10
        assert all(int(m.track_id.split(":")[1]) >= 10 for m in matches)
    finally:
        await client.close()


async def test_clear_all_drops_unopened_table_and_propagates_errors(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "lancedb"
    # client2 connects before any table exists (_table is None), while client1 writes to disk.
    client2 = LanceDBClient(db_path, vector_dimension=8)
    await client2.connect()
    client1 = LanceDBClient(db_path, vector_dimension=8)
    await client1.connect()
    await client1.upsert_many([{"id": "t:1", "vector": [0.1] * 8}])
    await client1.close()

    try:
        assert client2._table is None
        with patch.object(
            client2._db, "drop_table", side_effect=OSError("locked on disk")
        ), pytest.raises(OSError, match="locked on disk"):
            await client2.clear_all()

        # Without failure, clear_all drops the unopened on-disk table.
        await client2.clear_all()
        assert "track_vectors" not in client2._list_tables()
        # Clearing again when absent is a clean no-op.
        await client2.clear_all()
    finally:
        await client2.close()


async def test_small_table_compacts_accumulated_fragments_without_ivf_threshold(
    tmp_path: Path,
) -> None:
    client = LanceDBClient(
        tmp_path / "lancedb_compact",
        vector_dimension=8,
        auto_index_on_upsert=False,
    )
    await client.connect()
    try:
        for i in range(25):
            await client.upsert_many([{"id": f"t:{i}", "vector": [0.1 + i * 0.01] * 8}])

        table = await client._ensure_table()
        assert len(table.to_lance().get_fragments()) >= 20

        ran = await client.ensure_index_up_to_date(index_threshold=10_000, wait=True)
        assert ran is True
        assert len(table.to_lance().get_fragments()) == 1
        assert list(table.list_indices()) == []
    finally:
        await client.close()


async def test_nan_inf_guards_corrupt_vector_warnings_no_table_on_pure_reads_and_write_serialization(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    import pyarrow as pa

    client = LanceDBClient(
        tmp_path / "lancedb_guards",
        vector_dimension=4,
        auto_index_on_upsert=False,
    )
    await client.connect()
    try:
        # 1. Pure reads on an empty DB must NOT create the table on disk
        assert await client.count() == 0
        assert await client.search([1.0, 0.0, 0.0, 0.0], limit=5) == ()
        assert await client.get_vector("t:1") is None
        assert await client.get_vectors(["t:1"]) == {}
        assert await client.fetch_seed_vectors(["t:1"]) == {}
        assert await client.compute_taste_vector(["t:1"]) is None
        assert await client.compute_similarity_to_vector([1.0, 0.0, 0.0, 0.0]) == {}
        assert (
            await client.score_track_ids_against_vector([1.0, 0.0, 0.0, 0.0], ["t:1"])
            == {}
        )
        assert client._table is None
        assert client._list_tables() == []

        # 2. NaN / Inf rejected at upsert_many and search boundaries before touching disk
        with pytest.raises(ValueError, match=r"non-finite|NaN|Inf"):
            await client.upsert_many([{"id": "bad_nan", "vector": [1.0, float("nan"), 0.0, 0.0]}])
        with pytest.raises(ValueError, match=r"non-finite|NaN|Inf"):
            await client.upsert_many([{"id": "bad_inf", "vector": [1.0, float("inf"), 0.0, 0.0]}])
        assert client._list_tables() == []

        with pytest.raises(ValueError, match=r"non-finite|NaN|Inf"):
            await client.search([float("nan"), 0.0, 0.0, 0.0], limit=5)
        with pytest.raises(ValueError, match=r"non-finite|NaN|Inf"):
            await client.search([float("-inf"), 0.0, 0.0, 0.0], limit=5)

        # 3. Valid write succeeds, and corrupt stored NaN/Inf vectors log WARNING instead of scoring 100.0%
        await client.upsert_many([{"id": "t:good", "vector": [1.0, 0.0, 0.0, 0.0]}])
        table = client._table
        assert table is not None
        # Simulate pre-existing on-disk Lance fragment returning corrupt NaN/Inf vectors
        corrupt_arrow = pa.Table.from_pydict(
            {
                "id": ["t:good", "t:corrupt_nan", "t:corrupt_inf"],
                "vector": [
                    [1.0, 0.0, 0.0, 0.0],
                    [float("nan"), 0.0, 0.0, 0.0],
                    [float("inf"), 0.0, 0.0, 0.0],
                ],
            },
            schema=pa.schema(
                [
                    pa.field("id", pa.string()),
                    pa.field("vector", pa.list_(pa.float16(), 4)),
                ]
            ),
        )

        class _CorruptScanner:
            def to_batches(self):
                return corrupt_arrow.to_batches()

        class _CorruptLanceDataset:
            def scanner(self, **_kwargs):
                return _CorruptScanner()

            def to_table(self, **_kwargs):
                return corrupt_arrow

        orig_to_lance = table.to_lance
        table.to_lance = lambda: _CorruptLanceDataset()  # type: ignore[method-assign]
        try:
            with caplog.at_level(logging.WARNING):
                sim_all = await client.compute_similarity_to_vector([1.0, 0.0, 0.0, 0.0])
                sim_ids = await client.score_track_ids_against_vector(
                    [1.0, 0.0, 0.0, 0.0], ["t:good", "t:corrupt_nan", "t:corrupt_inf"]
                )
                seeds_map = await client.fetch_seed_vectors(
                    ["t:good", "t:corrupt_nan", "t:corrupt_inf"]
                )
        finally:
            table.to_lance = orig_to_lance  # type: ignore[method-assign]

        assert "t:corrupt_nan" not in sim_all
        assert "t:corrupt_inf" not in sim_all
        assert sim_all.get("t:good") == 100.0
        assert "t:corrupt_nan" not in sim_ids
        assert "t:corrupt_inf" not in sim_ids
        assert sim_ids.get("t:good") == 100.0
        assert "t:corrupt_nan" not in seeds_map
        assert "t:corrupt_inf" not in seeds_map
        assert "t:good" in seeds_map
        assert any(rec.levelno >= logging.WARNING for rec in caplog.records)

        # 4. Writes, deletes, and clear_all serialize against _maintenance_lock
        await client._maintenance_lock.acquire()
        write_done = False

        async def _blocked_upsert() -> None:
            nonlocal write_done
            await client.upsert_many([{"id": "t:2", "vector": [0.0, 1.0, 0.0, 0.0]}])
            write_done = True

        t_up = asyncio.create_task(_blocked_upsert())
        await asyncio.sleep(0.03)
        assert write_done is False
        client._maintenance_lock.release()
        await t_up
        assert write_done is True

        await client._maintenance_lock.acquire()
        clear_done = False

        async def _blocked_clear() -> None:
            nonlocal clear_done
            await client.clear_all()
            clear_done = True

        t_cl = asyncio.create_task(_blocked_clear())
        await asyncio.sleep(0.03)
        assert clear_done is False
        client._maintenance_lock.release()
        await t_cl
        assert clear_done is True
    finally:
        await client.close()


async def test_maest_519d_index_creation_falls_back_to_ivf_flat_and_rejects_non_finite(
    tmp_path: Path,
) -> None:
    import pyarrow as pa
    from lancedb.index import IvfPq

    from data.datasources import local as local_pkg
    from data.datasources.local import lancedb_client as lancedb_mod
    from data.datasources.local.lancedb_client import (
        MAEST_DIMENSION,
        MUQ_LARGE_DIMENSION,
        MUQ_MULAN_DIMENSION,
        SET_VECTOR_SCHEMA,
        DomainMeansSnapshot,
        _select_pq_sub_vectors,
    )

    assert not hasattr(lancedb_mod, "CLAP_DIMENSION")
    assert not hasattr(local_pkg, "CLAP_DIMENSION")
    assert local_pkg.MUQ_MULAN_DIMENSION == 512
    assert local_pkg.MUQ_LARGE_DIMENSION == 1024
    assert local_pkg.DomainMeansSnapshot is DomainMeansSnapshot
    assert MUQ_MULAN_DIMENSION == 512
    assert MUQ_LARGE_DIMENSION == 1024
    assert MAEST_DIMENSION == 519
    assert SET_VECTOR_SCHEMA.field("vector").type == pa.list_(
        pa.float16(), MUQ_MULAN_DIMENSION
    )
    assert _select_pq_sub_vectors(1024) == 64
    assert _select_pq_sub_vectors(512) == 32
    assert _select_pq_sub_vectors(64) == 32
    assert _select_pq_sub_vectors(100) == 50
    assert _select_pq_sub_vectors(519) is None
    assert _select_pq_sub_vectors(4) is None

    large_client = LanceDBClient(
        tmp_path / "lancedb_large_cfg",
        table_name="muq_large_vectors",
        vector_dimension=MUQ_LARGE_DIMENSION,
        include_embed_source=True,
        auto_index_on_upsert=False,
    )
    large_cfg = large_client._build_vector_index_config(15_000)
    assert isinstance(large_cfg, IvfPq)
    assert getattr(large_cfg, "num_sub_vectors", None) == 64 or (
        large_cfg.to_dict().get("num_sub_vectors") == 64
        if hasattr(large_cfg, "to_dict")
        else False
    )

    rng = np.random.default_rng(42)
    client = LanceDBClient(
        tmp_path / "lancedb_maest",
        table_name="maest_vectors",
        vector_dimension=MAEST_DIMENSION,
        auto_index_on_upsert=False,
    )
    await client.connect()
    try:
        bad_vec = [0.1] * MAEST_DIMENSION
        bad_vec[10] = float("nan")
        with pytest.raises(ValueError, match=r"non-finite|NaN|Inf"):
            await client.upsert_many([{"id": "bad:nan", "vector": bad_vec}])

        rows = [
            {
                "id": f"m:{i}",
                "vector": rng.normal(size=(MAEST_DIMENSION,)).astype(np.float16).tolist(),
            }
            for i in range(120)
        ]
        await client.upsert_many(rows)
        created = await client.ensure_index_up_to_date(
            min_unindexed=10, index_threshold=50, wait=True
        )
        assert created is True

        table = await client._ensure_table()
        indices = list(table.list_indices())
        assert indices
        hits = await client.search(rows[0]["vector"], limit=3)
        assert hits and hits[0].track_id == "m:0"

        # 3x rebuild path also succeeds cleanly without 519 % 32 crash
        more = [
            {
                "id": f"m:{120 + i}",
                "vector": rng.normal(size=(MAEST_DIMENSION,)).astype(np.float16).tolist(),
            }
            for i in range(240)
        ]
        await client.upsert_many(more)
        rebuilt = await client.ensure_index_up_to_date(
            min_unindexed=10, index_threshold=50, wait=True
        )
        assert rebuilt is True
        indices_after = list(table.list_indices())
        assert indices_after
        stats = table.index_stats(indices_after[0].name)
        assert stats is not None and stats.num_unindexed_rows == 0
    finally:
        await client.close()


async def test_include_embed_source_property_schema_and_upsert_validation(
    tmp_path: Path,
) -> None:
    default_client = LanceDBClient(tmp_path / "default_db", vector_dimension=4)
    assert default_client.include_embed_source is False
    with pytest.raises(AttributeError):
        default_client.include_embed_source = True  # type: ignore[misc]

    client = LanceDBClient(
        tmp_path / "muq_db",
        table_name="muq_mulan_vectors",
        vector_dimension=4,
        include_embed_source=True,
        auto_index_on_upsert=False,
    )
    assert client.include_embed_source is True
    await client.connect()
    try:
        for bad_row in (
            {"id": "t:missing", "vector": [1.0, 0.0, 0.0, 0.0]},
            {"id": "t:none", "vector": [1.0, 0.0, 0.0, 0.0], "embed_source": None},
            {"id": "t:empty", "vector": [1.0, 0.0, 0.0, 0.0], "embed_source": ""},
            {"id": "t:ws", "vector": [1.0, 0.0, 0.0, 0.0], "embed_source": "   "},
            {
                "id": "t:padded",
                "vector": [1.0, 0.0, 0.0, 0.0],
                "embed_source": " preview ",
            },
            {"id": "t:bad", "vector": [1.0, 0.0, 0.0, 0.0], "embed_source": "bogus"},
            {"id": "t:int", "vector": [1.0, 0.0, 0.0, 0.0], "embed_source": 123},
        ):
            with pytest.raises(ValueError, match="embed_source"):
                await client.upsert_many([bad_row])
        assert client._list_tables() == []

        await client.upsert_many(
            [
                {"id": "t:p", "vector": [1.0, 0.0, 0.0, 0.0], "embed_source": "preview"},
                {
                    "id": "t:c",
                    "vector": [0.0, 1.0, 0.0, 0.0],
                    "embed_source": "local_core",
                },
                {
                    "id": "t:s",
                    "vector": [0.0, 0.0, 1.0, 0.0],
                    "embed_source": "local_segment",
                },
            ]
        )
        table = await client._ensure_table()
        assert "embed_source" in table.schema.names
    finally:
        await client.close()


async def test_compute_domain_means_streaming_skips_invalid_and_maps_local_segment(
    tmp_path: Path,
) -> None:
    import pyarrow as pa

    from data.datasources.local.lancedb_client import DomainMeansSnapshot

    empty_client = LanceDBClient(
        tmp_path / "empty_means",
        vector_dimension=4,
        include_embed_source=True,
        auto_index_on_upsert=False,
    )
    await empty_client.connect()
    try:
        assert await empty_client.compute_domain_means() is None
    finally:
        await empty_client.close()

    client = LanceDBClient(
        tmp_path / "means_db",
        table_name="muq_mulan_vectors",
        vector_dimension=4,
        include_embed_source=True,
        auto_index_on_upsert=False,
    )
    await client.connect()
    try:
        await client.upsert_many(
            [
                {"id": "t:p1", "vector": [2.0, 0.0, 0.0, 0.0], "embed_source": "preview"},
                {"id": "t:p2", "vector": [0.0, 2.0, 0.0, 0.0], "embed_source": "preview"},
                {
                    "id": "t:lc",
                    "vector": [0.0, 0.0, 3.0, 0.0],
                    "embed_source": "local_core",
                },
                {
                    "id": "t:ls",
                    "vector": [0.0, 0.0, 0.0, 4.0],
                    "embed_source": "local_segment",
                },
            ]
        )
        snap = await client.compute_domain_means(batch_size=2)
        assert isinstance(snap, DomainMeansSnapshot)
        assert snap.preview_count == 2
        assert snap.local_count == 2
        inv_sqrt2 = 1.0 / np.sqrt(2.0)
        assert np.allclose(snap.preview_mean, [inv_sqrt2, inv_sqrt2, 0.0, 0.0], atol=1e-6)
        assert np.allclose(snap.local_mean, [0.0, 0.0, inv_sqrt2, inv_sqrt2], atol=1e-6)
        assert np.allclose(snap.global_mean, [0.5, 0.5, 0.5, 0.5], atol=1e-6)

        # Inject null, NaN, Inf, zero-norm, None source, and cancelling vectors
        schema = pa.schema(
            [
                pa.field("vector", pa.list_(pa.float16(), 4)),
                pa.field("embed_source", pa.string()),
            ]
        )
        corrupt_arrow = pa.Table.from_pydict(
            {
                "vector": [
                    None,
                    [float("nan"), 0.0, 0.0, 0.0],
                    [float("inf"), 0.0, 0.0, 0.0],
                    [0.0, 0.0, 0.0, 0.0],
                    [1.0, 0.0, 0.0, 0.0],
                    [-1.0, 0.0, 0.0, 0.0],
                    [0.0, 5.0, 0.0, 0.0],
                ],
                "embed_source": [
                    "preview",
                    "preview",
                    "local_core",
                    "local_segment",
                    "preview",
                    None,
                    "local_segment",
                ],
            },
            schema=schema,
        )

        class _MockScanner:
            def to_batches(self):
                return corrupt_arrow.to_batches(max_chunksize=2)

        class _MockDataset:
            schema = corrupt_arrow.schema

            def scanner(self, **kwargs):
                assert kwargs["columns"] == ["vector", "embed_source"]
                return _MockScanner()

        table = await client._ensure_table()
        orig_to_lance = table.to_lance
        table.to_lance = lambda: _MockDataset()  # type: ignore[method-assign]
        try:
            corrupt_snap = await client.compute_domain_means(batch_size=2)
        finally:
            table.to_lance = orig_to_lance  # type: ignore[method-assign]

        assert corrupt_snap is not None
        assert corrupt_snap.preview_count == 2
        assert corrupt_snap.local_count == 1
        assert corrupt_snap.preview_mean is None  # [1,0,0,0] + [-1,0,0,0] == 0
        assert np.allclose(corrupt_snap.local_mean, [0.0, 1.0, 0.0, 0.0], atol=1e-6)
        assert np.allclose(corrupt_snap.global_mean, [0.0, 1.0, 0.0, 0.0], atol=1e-6)
    finally:
        await client.close()

    # Fallback when embed_source column is absent (e.g., maest_vectors)
    no_src_client = LanceDBClient(
        tmp_path / "no_src_means",
        vector_dimension=4,
        include_embed_source=False,
        auto_index_on_upsert=False,
    )
    await no_src_client.connect()
    try:
        await no_src_client.upsert_many(
            [
                {"id": "a", "vector": [3.0, 0.0, 0.0, 0.0]},
                {"id": "b", "vector": [0.0, 4.0, 0.0, 0.0]},
            ]
        )
        fb = await no_src_client.compute_domain_means(batch_size=1)
        assert fb is not None
        assert fb.preview_count == 2
        assert fb.local_count == 0
        assert fb.local_mean is None
        inv_sqrt2 = 1.0 / np.sqrt(2.0)
        assert np.allclose(fb.preview_mean, [inv_sqrt2, inv_sqrt2, 0.0, 0.0], atol=1e-6)
        assert np.allclose(fb.global_mean, [inv_sqrt2, inv_sqrt2, 0.0, 0.0], atol=1e-6)
    finally:
        await no_src_client.close()


async def test_fetch_vectors_with_sources_bounded_and_guards_invalid(
    tmp_path: Path,
) -> None:
    import pyarrow as pa

    client = LanceDBClient(
        tmp_path / "fetch_src_db",
        table_name="muq_large_vectors",
        vector_dimension=4,
        include_embed_source=True,
        auto_index_on_upsert=False,
    )
    await client.connect()
    try:
        assert await client.fetch_vectors_with_sources([]) == {}
        assert await client.fetch_vectors_with_sources(["t:1"]) == {}

        await client.upsert_many(
            [
                {"id": "t:1", "vector": [1.0, 0.0, 0.0, 0.0], "embed_source": "preview"},
                {
                    "id": "t:2",
                    "vector": [0.0, 1.0, 0.0, 0.0],
                    "embed_source": "local_core",
                },
                {
                    "id": "t:3",
                    "vector": [0.0, 0.0, 1.0, 0.0],
                    "embed_source": "local_segment",
                },
            ]
        )
        got = await client.fetch_vectors_with_sources(
            ["t:1", "t:2", "t:2", "t:3", "t:missing"], batch_size=2
        )
        assert set(got.keys()) == {"t:1", "t:2", "t:3"}
        assert got["t:1"][1] == "preview"
        assert got["t:2"][1] == "local_core"
        assert got["t:3"][1] == "local_segment"
        assert np.allclose(got["t:1"][0], [1.0, 0.0, 0.0, 0.0], atol=1e-4)

        schema = pa.schema(
            [
                pa.field("id", pa.string()),
                pa.field("vector", pa.list_(pa.float16(), 4)),
                pa.field("embed_source", pa.string()),
            ]
        )
        corrupt = pa.Table.from_pydict(
            {
                "id": ["t:null", "t:nan", "t:blank", "t:ok"],
                "vector": [
                    None,
                    [float("nan"), 0.0, 0.0, 0.0],
                    [0.0, 1.0, 0.0, 0.0],
                    [1.0, 0.0, 0.0, 0.0],
                ],
                "embed_source": ["preview", "preview", "   ", "local_core"],
            },
            schema=schema,
        )

        class _CorruptDataset:
            schema = corrupt.schema

            def to_table(self, **_kwargs):
                return corrupt

        table = await client._ensure_table()
        orig_to_lance = table.to_lance
        table.to_lance = lambda: _CorruptDataset()  # type: ignore[method-assign]
        try:
            filtered = await client.fetch_vectors_with_sources(
                ["t:null", "t:nan", "t:blank", "t:ok"]
            )
        finally:
            table.to_lance = orig_to_lance  # type: ignore[method-assign]

        assert set(filtered.keys()) == {"t:blank", "t:ok"}
        assert filtered["t:blank"][1] is None
        assert filtered["t:ok"][1] == "local_core"
    finally:
        await client.close()

    # Fallback when embed_source column is absent
    legacy = LanceDBClient(
        tmp_path / "fetch_no_src",
        vector_dimension=4,
        include_embed_source=False,
        auto_index_on_upsert=False,
    )
    await legacy.connect()
    try:
        await legacy.upsert_many([{"id": "x:1", "vector": [0.5, 0.5, 0.0, 0.0]}])
        res = await legacy.fetch_vectors_with_sources(["x:1"])
        assert set(res.keys()) == {"x:1"}
        assert res["x:1"][1] is None
        assert np.allclose(res["x:1"][0], [0.5, 0.5, 0.0, 0.0], atol=1e-3)
    finally:
        await legacy.close()


async def test_fetch_vectors_with_sources_logs_warning_on_chunk_failure(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    client = LanceDBClient(
        tmp_path / "fetch_warn_db",
        table_name="muq_large_vectors",
        vector_dimension=4,
        include_embed_source=True,
        auto_index_on_upsert=False,
    )
    await client.connect()
    try:
        await client.upsert_many(
            [
                {"id": "t:1", "vector": [1.0, 0.0, 0.0, 0.0], "embed_source": "preview"},
                {"id": "t:2", "vector": [0.0, 1.0, 0.0, 0.0], "embed_source": "local_core"},
            ]
        )
        table = await client._ensure_table()
        orig_ds = table.to_lance()

        class _FlakyDataset:
            schema = orig_ds.schema

            def to_table(self, *, filter: str, columns: list[str]):
                if "'t:1'" in filter:
                    raise RuntimeError("corrupt fragment")
                return orig_ds.to_table(filter=filter, columns=columns)

        orig_to_lance = table.to_lance
        table.to_lance = lambda: _FlakyDataset()  # type: ignore[method-assign]
        try:
            with caplog.at_level(logging.WARNING, logger="data.datasources.local.lancedb_client"):
                got = await client.fetch_vectors_with_sources(["t:1", "t:2"], batch_size=1)
        finally:
            table.to_lance = orig_to_lance  # type: ignore[method-assign]

        assert set(got.keys()) == {"t:2"}
        assert any(
            "Failed to fetch vector chunk from muq_large_vectors" in rec.message
            and "corrupt fragment" in rec.message
            for rec in caplog.records
        )
    finally:
        await client.close()

