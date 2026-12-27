"""Matched local vs Colab v2 indexing benchmark and parity verification."""

from __future__ import annotations

import json
import math
import shutil
import statistics
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from data.datasources.local.lancedb_client import (
    MAEST_DIMENSION,
    MUQ_LARGE_DIMENSION,
    MUQ_MULAN_DIMENSION,
    LanceDBClient,
)
from data.datasources.local.sqlite_client import SQLiteClient
from domain.value_objects.audio_features import CamelotKey

from .importer import import_results_to_catalog
from .manifest import ManifestRow, read_manifest
from .results_format import (
    detect_results_engine,
    validate_maest_results,
    validate_multi_results,
)
from .search_verify import (
    SearchVerificationSummary,
    inspect_searchable_tracks,
    verify_local_search_on_ids,
)
from .storage_guard import (
    build_isolated_settings,
    refuse_live_storage,
    require_fresh_dir,
    resolve_explicit_storage_paths,
)

BenchmarkEngine = Literal["muq", "maest", "all"]


@dataclass(frozen=True, slots=True)
class ManualTimings:
    """User-recorded continuous Connect-to-download stopwatch time (seconds)."""

    colab_elapsed_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.colab_elapsed_seconds is not None and self.colab_elapsed_seconds < 0:
            raise ValueError("colab_elapsed_seconds must not be negative")


@dataclass(frozen=True, slots=True)
class SideOutcomeSummary:
    """Attempted, failed, committed, and newly searchable counts for one side."""

    label: str
    storage_dir: str
    attempted: int
    failed: int
    newly_committed: int
    embedded_before: int
    embedded_after: int
    newly_searchable: int
    processing_seconds: float
    processing_tracks_per_min: float
    e2e_seconds: float
    e2e_searchable_tracks_per_min: float
    search_verification: SearchVerificationSummary


def _copy_snapshot(snapshot_dir: Path, dest_dir: Path) -> None:
    if not (snapshot_dir / "app.db").is_file() or not (snapshot_dir / "lancedb").is_dir():
        raise FileNotFoundError(
            f"Snapshot directory must contain app.db and lancedb/: {snapshot_dir}"
        )
    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(snapshot_dir / "app.db", dest_dir / "app.db")
    for extra in ("app.db-wal", "app.db-shm"):
        src_extra = snapshot_dir / extra
        if src_extra.is_file():
            shutil.copy2(src_extra, dest_dir / extra)
    shutil.copytree(snapshot_dir / "lancedb", dest_dir / "lancedb")


def clone_disposable_snapshot(
    snapshot_dir: Path,
    dest_dir: Path,
    *,
    repo_root: Path | None = None,
) -> tuple[Path, Path, Path]:
    """Copy a disposable SQLite + LanceDB snapshot into a fresh non-existent ``dest_dir``."""
    resolved_snapshot, _, _ = resolve_explicit_storage_paths(
        snapshot_dir, repo_root=repo_root
    )
    resolved_dest = require_fresh_dir(
        dest_dir,
        snapshot_dir=resolved_snapshot,
        repo_root=repo_root,
        label="disposable catalog destination",
    )
    _copy_snapshot(resolved_snapshot, resolved_dest)
    return resolved_dest, (resolved_dest / "app.db").resolve(), (resolved_dest / "lancedb").resolve()


def _engine_columns(engine: BenchmarkEngine) -> tuple[str, ...]:
    if engine == "maest":
        return ("maest_embedded",)
    if engine == "muq":
        return ("muq_mulan_embedded", "muq_large_embedded")
    return ("muq_mulan_embedded", "muq_large_embedded", "maest_embedded")


def _engine_vector_tables(engine: BenchmarkEngine) -> tuple[tuple[str, int, bool], ...]:
    mulan = ("muq_mulan_vectors", MUQ_MULAN_DIMENSION, True)
    large = ("muq_large_vectors", MUQ_LARGE_DIMENSION, True)
    maest = ("maest_vectors", MAEST_DIMENSION, False)
    if engine == "maest":
        return (maest,)
    if engine == "muq":
        return (mulan, large)
    return (mulan, large, maest)


async def _verify_snapshot_frozen_workload(
    snapshot_dir: Path,
    manifest_rows: Sequence[ManifestRow],
    *,
    engine: BenchmarkEngine = "muq",
) -> set[str]:
    """Verify read-only that every manifest ID is still pending with the same preview URL."""
    sqlite_path = snapshot_dir / "app.db"
    lancedb_path = snapshot_dir / "lancedb"
    if not sqlite_path.is_file():
        raise FileNotFoundError(f"Snapshot SQLite database not found: {sqlite_path}")
    if not lancedb_path.is_dir():
        raise FileNotFoundError(f"Snapshot LanceDB directory not found: {lancedb_path}")

    flag_cols = _engine_columns(engine)
    flag_sql = ", ".join(flag_cols)
    sqlite = SQLiteClient(
        sqlite_path,
        read_only=True,
        initialize_schema=False,
        required_tracks_columns=(
            "id",
            "preview_url",
            *flag_cols,
            "source",
            "local_path",
            "index_failures",
        ),
    )
    manifest_ids = [row.track_id for row in manifest_rows]
    expected_url_by_id = {row.track_id: row.preview_url for row in manifest_rows}

    await sqlite.connect()
    try:
        rows_by_id: dict[str, Any] = {}
        for start in range(0, len(manifest_ids), 500):
            chunk = manifest_ids[start : start + 500]
            placeholders = ", ".join("?" for _ in chunk)
            rows = await sqlite.fetchall(
                f"""
                SELECT id, preview_url, {flag_sql}, source, local_path, index_failures
                FROM tracks
                WHERE id IN ({placeholders})
                """,
                tuple(chunk),
            )
            for row in rows:
                rows_by_id[str(row["id"])] = row

        missing = [tid for tid in manifest_ids if tid not in rows_by_id]
        if missing:
            raise ValueError(
                f"Snapshot missing {len(missing)} manifest track ID(s): {', '.join(missing[:5])}"
            )

        not_pending: list[str] = []
        url_mismatches: list[str] = []
        non_eligible: list[str] = []
        for tid in manifest_ids:
            row = rows_by_id[tid]
            if any(int(row[col] or 0) != 0 for col in flag_cols):
                not_pending.append(tid)
            if str(row["source"] or "") == "local" or str(row["local_path"] or "").strip():
                non_eligible.append(f"{tid}(local)")
            if int(row["index_failures"] or 0) >= 3:
                non_eligible.append(f"{tid}(failures={row['index_failures']})")
            snap_url = str(row["preview_url"] or "").strip()
            if snap_url != expected_url_by_id[tid]:
                url_mismatches.append(tid)

        if not_pending:
            raise ValueError(
                f"Snapshot has {len(not_pending)} manifest track(s) already embedded for "
                f"engine={engine!r} (not pending): {', '.join(not_pending[:5])}"
            )
        if non_eligible:
            raise ValueError(
                f"Snapshot has {len(non_eligible)} manifest track(s) ineligible for local indexing: "
                f"{', '.join(non_eligible[:5])}"
            )
        if url_mismatches:
            raise ValueError(
                f"Snapshot preview_url differs from frozen manifest for {len(url_mismatches)} track(s): "
                f"{', '.join(url_mismatches[:5])}"
            )

        for table_name, dim, inc_src in _engine_vector_tables(engine):
            if not (lancedb_path / f"{table_name}.lance").is_dir():
                continue
            store = LanceDBClient(
                lancedb_path,
                table_name=table_name,
                vector_dimension=dim,
                include_embed_source=inc_src,
                auto_index_on_upsert=False,
                read_only=True,
            )
            try:
                await store.connect()
                existing_vecs = await store.get_vectors(manifest_ids)
                if existing_vecs:
                    sample = ", ".join(sorted(existing_vecs)[:5])
                    raise ValueError(
                        f"Snapshot LanceDB table {table_name!r} already contains vectors for "
                        f"{len(existing_vecs)} manifest track(s): {sample}"
                    )
            finally:
                await store.close()
        return set()
    finally:
        await sqlite.close()


def _percentile(sorted_vals: Sequence[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(q * (len(sorted_vals) - 1))))
    return sorted_vals[idx]


def _compare_paired_outputs(
    common_ids: Sequence[str],
    data_a: dict[str, tuple[float | None, str | None, tuple[float, ...]]],
    data_b: dict[str, tuple[float | None, str | None, tuple[float, ...]]],
) -> dict[str, Any]:
    cosines: list[tuple[str, float]] = []
    bpm_diffs: list[dict[str, Any]] = []
    bpm_only_a = 0
    bpm_only_b = 0
    bpm_both_null = 0

    key_both_present = 0
    key_exact = 0
    key_harmonic = 0
    key_only_a = 0
    key_only_b = 0
    key_both_null = 0
    key_discrepancies: list[dict[str, Any]] = []

    for tid in common_ids:
        bpm_a, key_a, vec_a = data_a[tid]
        bpm_b, key_b, vec_b = data_b[tid]

        dot = math.fsum(a * b for a, b in zip(vec_a, vec_b, strict=True))
        na = math.sqrt(math.fsum(a * a for a in vec_a))
        nb = math.sqrt(math.fsum(b * b for b in vec_b))
        cos = max(-1.0, min(1.0, dot / (na * nb))) if na > 0 and nb > 0 else 0.0
        cosines.append((tid, cos))

        if bpm_a is not None and bpm_b is not None:
            bpm_diffs.append(
                {
                    "track_id": tid,
                    "bpm_a": bpm_a,
                    "bpm_b": bpm_b,
                    "abs_diff": round(abs(bpm_a - bpm_b), 2),
                }
            )
        elif bpm_a is not None:
            bpm_only_a += 1
        elif bpm_b is not None:
            bpm_only_b += 1
        else:
            bpm_both_null += 1

        if key_a is not None and key_b is not None:
            key_both_present += 1
            if key_a == key_b:
                key_exact += 1
                key_harmonic += 1
            else:
                compat = CamelotKey(key_a).is_harmonic_compatible(CamelotKey(key_b))
                if compat:
                    key_harmonic += 1
                key_discrepancies.append(
                    {
                        "track_id": tid,
                        "key_a": key_a,
                        "key_b": key_b,
                        "harmonic_compatible": compat,
                    }
                )
        elif key_a is not None:
            key_only_a += 1
        elif key_b is not None:
            key_only_b += 1
        else:
            key_both_null += 1

    sorted_cos = sorted(c for _, c in cosines)
    worst_cosines = [
        {"track_id": tid, "cosine": round(c, 6)}
        for tid, c in sorted(cosines, key=lambda item: item[1])[:5]
    ]

    sorted_bpm_vals = sorted(d["abs_diff"] for d in bpm_diffs)
    worst_bpm = sorted(bpm_diffs, key=lambda d: d["abs_diff"], reverse=True)[:5]

    return {
        "common_succeeded_count": len(common_ids),
        "embedding_cosine": {
            "count": len(sorted_cos),
            "min": round(sorted_cos[0], 6) if sorted_cos else None,
            "p5": round(_percentile(sorted_cos, 0.05), 6) if sorted_cos else None,
            "median": round(statistics.median(sorted_cos), 6) if sorted_cos else None,
            "mean": round(statistics.fmean(sorted_cos), 6) if sorted_cos else None,
            "max": round(sorted_cos[-1], 6) if sorted_cos else None,
            "below_0_99_count": sum(1 for c in sorted_cos if c < 0.99),
            "worst_discrepancies": worst_cosines,
        },
        "bpm": {
            "both_present": len(bpm_diffs),
            "only_local": bpm_only_a,
            "only_colab": bpm_only_b,
            "both_null": bpm_both_null,
            "within_0_5_bpm": sum(1 for v in sorted_bpm_vals if v <= 0.5),
            "within_1_0_bpm": sum(1 for v in sorted_bpm_vals if v <= 1.0),
            "median_abs_diff": (
                round(statistics.median(sorted_bpm_vals), 2) if sorted_bpm_vals else None
            ),
            "mean_abs_diff": (
                round(statistics.fmean(sorted_bpm_vals), 2) if sorted_bpm_vals else None
            ),
            "max_abs_diff": round(sorted_bpm_vals[-1], 2) if sorted_bpm_vals else None,
            "worst_discrepancies": worst_bpm,
        },
        "camelot_key": {
            "both_present": key_both_present,
            "only_local": key_only_a,
            "only_colab": key_only_b,
            "both_null": key_both_null,
            "exact_matches": key_exact,
            "exact_agreement_pct": (
                round(key_exact / key_both_present * 100.0, 2)
                if key_both_present
                else None
            ),
            "harmonic_compatible_matches": key_harmonic,
            "harmonic_agreement_pct": (
                round(key_harmonic / key_both_present * 100.0, 2)
                if key_both_present
                else None
            ),
            "worst_discrepancies": key_discrepancies[:10],
        },
    }


async def _count_embedded_for_engine(repo: Any, engine: BenchmarkEngine) -> int:
    if engine == "maest":
        return int(await repo.count_maest_embedded())
    if engine == "muq":
        return int(await repo.count_muq_mulan_embedded())
    return int(await repo.count_embedded())


async def run_matched_benchmark(
    *,
    manifest_path: Path,
    results_path: Path,
    snapshot_dir: Path,
    work_dir: Path,
    manual_timings: ManualTimings | None = None,
    local_container_factory: Any | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Execute matched Copy A (local) vs Copy B (Colab v2 import) benchmark & comparison."""
    resolved_manifest = manifest_path.expanduser().resolve()
    resolved_results = results_path.expanduser().resolve()
    resolved_snapshot, _, _ = resolve_explicit_storage_paths(
        snapshot_dir, repo_root=repo_root
    )
    refuse_live_storage(
        resolved_manifest,
        resolved_results,
        repo_root=repo_root,
        label="benchmark input",
    )
    resolved_work = require_fresh_dir(
        work_dir,
        snapshot_dir=resolved_snapshot,
        repo_root=repo_root,
        label="work directory",
    )

    manifest_rows, manifest_sha256 = read_manifest(resolved_manifest)
    manifest_ids = [row.track_id for row in manifest_rows]
    if not resolved_results.is_file():
        raise FileNotFoundError(f"Results file not found: {resolved_results}")
    try:
        raw_results = json.loads(resolved_results.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Invalid JSON in results file {resolved_results}: {exc}") from exc

    engine: BenchmarkEngine = detect_results_engine(raw_results)
    if engine == "maest":
        validate_maest_results(
            raw_results,
            expected_manifest_sha256=manifest_sha256,
            expected_track_ids=manifest_ids,
        )
    else:
        validate_multi_results(
            raw_results,
            expected_manifest_sha256=manifest_sha256,
            expected_track_ids=manifest_ids,
            expected_engine=engine,
        )

    pre_searchable_ids = await _verify_snapshot_frozen_workload(
        resolved_snapshot, manifest_rows, engine=engine
    )

    copy_a_dir = (resolved_work / "copy_a_local").resolve()
    copy_b_dir = (resolved_work / "copy_b_colab").resolve()
    _copy_snapshot(resolved_snapshot, copy_a_dir)
    _copy_snapshot(resolved_snapshot, copy_b_dir)

    # ------------------------------------------------------------------
    # Copy A: Existing local indexer
    # ------------------------------------------------------------------
    settings_a = build_isolated_settings(copy_a_dir, repo_root=repo_root).replace(
        cpu_workers=6,
        track_batch_size=16,
        preview_concurrency=16,
    )
    if local_container_factory is not None:
        container_a = local_container_factory(settings_a)
    else:
        from container import Container

        container_a = Container(settings_a)

    t_local0 = time.monotonic()
    async with container_a:
        assert container_a.track_repository is not None
        assert container_a.index_catalog is not None
        embedded_before_a = await _count_embedded_for_engine(
            container_a.track_repository, engine
        )
        local_index_res = await container_a.index_catalog.execute(
            limit=len(manifest_ids),
            batch_size=16,
            track_ids=manifest_ids,
            maest_backfill_only=(engine == "maest"),
            muq_backfill_only=(engine == "muq"),
        )
        embedded_after_a = await _count_embedded_for_engine(
            container_a.track_repository, engine
        )
    local_proc_s = max(1e-6, time.monotonic() - t_local0)

    searchable_a_ids, searchable_a_data = await inspect_searchable_tracks(
        copy_a_dir, manifest_ids, engine=engine
    )
    newly_searchable_a_ids = searchable_a_ids - pre_searchable_ids
    verify_a, _ = await verify_local_search_on_ids(
        copy_a_dir, sorted(newly_searchable_a_ids)
    )
    newly_committed_a = max(0, embedded_after_a - embedded_before_a)
    local_e2e_s = local_proc_s + verify_a.elapsed_seconds

    summary_a = SideOutcomeSummary(
        label="local_copy_a",
        storage_dir=str(copy_a_dir),
        attempted=len(manifest_ids),
        failed=int(local_index_res.failed),
        newly_committed=newly_committed_a,
        embedded_before=embedded_before_a,
        embedded_after=embedded_after_a,
        newly_searchable=len(newly_searchable_a_ids),
        processing_seconds=round(local_proc_s, 3),
        processing_tracks_per_min=round(newly_committed_a / (local_proc_s / 60.0), 2),
        e2e_seconds=round(local_e2e_s, 3),
        e2e_searchable_tracks_per_min=round(
            len(newly_searchable_a_ids) / (local_e2e_s / 60.0), 2
        ),
        search_verification=verify_a,
    )

    # ------------------------------------------------------------------
    # Copy B: Validate & import Colab v2 results + verify local search
    # ------------------------------------------------------------------
    t_imp0 = time.monotonic()
    import_report = await import_results_to_catalog(
        resolved_manifest,
        resolved_results,
        copy_b_dir,
        apply=True,
        batch_size=16,
        engine=engine,
        repo_root=repo_root,
    )
    local_import_s = max(1e-6, time.monotonic() - t_imp0)

    searchable_b_ids, searchable_b_data = await inspect_searchable_tracks(
        copy_b_dir, manifest_ids, engine=engine
    )
    newly_searchable_b_ids = searchable_b_ids - pre_searchable_ids
    verify_b, _ = await verify_local_search_on_ids(
        copy_b_dir, sorted(newly_searchable_b_ids)
    )

    timings_cfg = manual_timings or ManualTimings()
    rt_timings = raw_results.get("runtime", {}).get("timings", {})
    colab_setup_s = float(rt_timings.get("setup_and_model_load_seconds") or 0.0)
    colab_upload_wait_s = float(rt_timings.get("upload_wait_seconds") or 0.0)
    colab_proc_s = max(1e-6, float(rt_timings.get("processing_seconds") or 0.0))
    colab_embed_call_s = float(rt_timings.get("embed_call_seconds") or 0.0)

    manual_supplied = timings_cfg.colab_elapsed_seconds is not None
    if manual_supplied:
        assert timings_cfg.colab_elapsed_seconds is not None
        remote_e2e_s = float(timings_cfg.colab_elapsed_seconds)
    else:
        remote_e2e_s = colab_setup_s + colab_upload_wait_s + colab_proc_s

    colab_e2e_s = max(1e-6, remote_e2e_s + local_import_s + verify_b.elapsed_seconds)
    untimed_overhead_s = (
        max(0.0, remote_e2e_s - (colab_setup_s + colab_upload_wait_s + colab_proc_s))
        if manual_supplied
        else None
    )

    summary_b = SideOutcomeSummary(
        label="colab_copy_b",
        storage_dir=str(copy_b_dir),
        attempted=import_report.requested_count,
        failed=import_report.error_outcomes,
        newly_committed=import_report.newly_committed,
        embedded_before=import_report.embedded_before,
        embedded_after=import_report.embedded_after,
        newly_searchable=len(newly_searchable_b_ids),
        processing_seconds=round(colab_proc_s, 3),
        processing_tracks_per_min=round(
            import_report.ok_outcomes / (colab_proc_s / 60.0), 2
        ),
        e2e_seconds=round(colab_e2e_s, 3),
        e2e_searchable_tracks_per_min=round(
            len(newly_searchable_b_ids) / (colab_e2e_s / 60.0), 2
        ),
        search_verification=verify_b,
    )

    common_ids = sorted(newly_searchable_a_ids & newly_searchable_b_ids)
    parity = _compare_paired_outputs(common_ids, searchable_a_data, searchable_b_data)

    report: dict[str, Any] = {
        "engine": engine,
        "manifest_path": str(resolved_manifest),
        "manifest_sha256": manifest_sha256,
        "results_path": str(resolved_results),
        "snapshot_dir": str(resolved_snapshot),
        "work_dir": str(resolved_work),
        "colab_runtime": {
            "gpu_name": raw_results.get("runtime", {}).get("gpu_name"),
            "cpu_fallback": raw_results.get("runtime", {}).get("cpu_fallback"),
            "models": raw_results.get("models") or raw_results.get("model"),
            "dependency_versions": raw_results.get("runtime", {}).get(
                "dependency_versions"
            ),
        },
        "colab_timing_breakdown_seconds": {
            "colab_connect_to_download": round(remote_e2e_s, 3),
            "local_validate_and_import": round(local_import_s, 3),
            "local_search_verification": round(verify_b.elapsed_seconds, 3),
            "total_end_to_end": round(colab_e2e_s, 3),
            "manual_stopwatch_supplied": manual_supplied,
        },
        "colab_stage_diagnostics_seconds": {
            "colab_setup_and_model_load": round(colab_setup_s, 3),
            "colab_manifest_upload_wait": round(colab_upload_wait_s, 3),
            "colab_processing": round(colab_proc_s, 3),
            "colab_embed_call": round(colab_embed_call_s, 3),
            "untimed_connect_and_download_overhead": (
                round(untimed_overhead_s, 3) if untimed_overhead_s is not None else None
            ),
        },
        "local_copy_a": asdict(summary_a),
        "colab_copy_b": asdict(summary_b),
        "paired_comparison": parity,
    }

    report_path = resolved_work / "comparison_report.json"
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    report["report_path"] = str(report_path)
    return report


__all__ = [
    "BenchmarkEngine",
    "ManualTimings",
    "SearchVerificationSummary",
    "SideOutcomeSummary",
    "clone_disposable_snapshot",
    "run_matched_benchmark",
]
