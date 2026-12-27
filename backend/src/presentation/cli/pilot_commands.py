"""CLI commands for the opt-in Google Colab indexing pilot workflow."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.table import Table

from container import Container, Settings

from .shared import _run, console, pilot_app


def _pilot_guard(fn: Any) -> Any:
    try:
        return fn()
    except (typer.Exit, typer.Abort):
        raise
    except Exception as exc:
        console.print(f"[red]Error:[/] {exc}")
        raise typer.Exit(1) from exc


def _fmt_size(num_bytes: int) -> str:
    mb = num_bytes / (1024 * 1024)
    if mb >= 1.0:
        return f"{mb:.2f} MiB ({num_bytes:,} B)"
    kb = num_bytes / 1024
    return f"{kb:.1f} KiB ({num_bytes:,} B)"


def _print_search_verification_report(report: Any) -> None:
    sv = report.verification
    table = Table(title="Offline Local Search Verification")
    table.add_column("Metric")
    table.add_column("Value", justify="right")
    table.add_row("Total embedded in catalog", str(report.total_embedded_in_catalog))
    table.add_row("Checked track IDs", str(report.checked_track_count))
    table.add_row("Locally searchable (SQLite+LanceDB)", str(report.locally_searchable_count))
    table.add_row("Reference track ID", str(sv.reference_track_id or "-"))
    table.add_row(
        "Reference BPM",
        f"{sv.reference_bpm:.1f}" if sv.reference_bpm is not None else "-",
    )
    table.add_row("Similarity query hits", str(sv.similarity_hits))
    table.add_row(
        f"BPM-filtered hits (±{sv.bpm_tolerance:g})",
        f"{sv.bpm_filtered_hits} (valid={sv.bpm_filter_all_valid})",
    )
    table.add_row("Query time (s)", f"{sv.elapsed_seconds:.3f}")
    console.print(table)
    if report.sample_matches:
        m_table = Table(title="Top Offline Similarity Matches")
        m_table.add_column("Track ID", style="dim")
        m_table.add_column("Artist")
        m_table.add_column("Title")
        m_table.add_column("Match %", justify="right")
        m_table.add_column("BPM", justify="right")
        m_table.add_column("Key", justify="center")
        for m in report.sample_matches:
            m_table.add_row(
                m.track_id,
                m.artist,
                m.title,
                f"{m.similarity_percent:.1f}",
                f"{m.bpm:g}" if m.bpm is not None else "-",
                m.camelot_key or "-",
            )
        console.print(m_table)


@pilot_app.command("export")
def pilot_export(
    snapshot_dir: Path = typer.Option(
        ...,
        "--snapshot-dir",
        help="Explicit disposable snapshot directory containing app.db and lancedb/.",
    ),
    output: Path = typer.Option(
        ...,
        "--output",
        help="Explicit output path for the frozen JSONL manifest.",
    ),
    limit: int = typer.Option(
        500,
        "--limit",
        min=1,
        help="Exact number of unique pending non-local tracks to export.",
    ),
    max_failures: int = typer.Option(
        3,
        "--max-failures",
        min=0,
        help="Exclude tracks with index_failures >= max_failures.",
    ),
    allow_fewer: bool = typer.Option(
        False,
        "--allow-fewer",
        help="Allow exporting fewer than --limit tracks if catalog has fewer eligible rows.",
    ),
    exclude_embedded_from: Path | None = typer.Option(
        None,
        "--exclude-embedded-from",
        help="Optional disposable catalog copy whose already-embedded IDs should be skipped.",
    ),
    engine: str = typer.Option(
        "muq",
        "--engine",
        help="Embedding engine for the Colab manifest ('muq', 'maest', or 'all').",
    ),
) -> None:
    """Export a frozen JSONL manifest (track_id + preview_url) from a disposable snapshot."""
    norm_engine = engine.strip().lower()
    if norm_engine not in ("muq", "maest", "all"):
        raise typer.BadParameter("--engine must be 'muq', 'maest', or 'all'")

    def _resolve() -> tuple[Path, Path, Path, Path | None]:
        r_dir, sql_path, _ = Container.pilot_resolve_storage(snapshot_dir)
        r_out = Container.pilot_refuse_protected_output(
            output, snapshot_dir=r_dir, label="manifest output"
        )
        r_excl: Path | None = None
        if exclude_embedded_from is not None:
            r_excl, _, _ = Container.pilot_resolve_storage(exclude_embedded_from)
        return r_dir, sql_path, r_out, r_excl

    resolved_dir, sqlite_path, resolved_output, resolved_excl = _pilot_guard(_resolve)

    console.print(f"[dim]Snapshot dir:[/] {resolved_dir}", soft_wrap=True)
    console.print(f"[dim]SQLite (RO):[/]  {sqlite_path}", soft_wrap=True)
    if resolved_excl is not None:
        console.print(f"[dim]Exclude from:[/] {resolved_excl}", soft_wrap=True)
    console.print(f"[dim]Manifest out:[/] {resolved_output}", soft_wrap=True)

    async def run() -> None:
        report: Any = await Container.pilot_export_manifest(
            snapshot_dir=resolved_dir,
            output_path=resolved_output,
            limit=limit,
            max_failures=max_failures,
            allow_fewer=allow_fewer,
            exclude_embedded_from=resolved_excl,
            engine=norm_engine,  # type: ignore[arg-type]
        )
        table = Table(title="Colab pilot manifest export")
        table.add_column("Metric")
        table.add_column("Value", justify="right")
        table.add_row("Engine", norm_engine)
        table.add_row("Selected tracks", str(report.selected_count))
        table.add_row("Scanned candidates", str(report.scanned_candidates))
        table.add_row("Skipped non-public URLs", str(report.skipped_non_public_url))
        table.add_row("Manifest SHA-256", report.manifest_sha256)
        console.print(table)

    _pilot_guard(lambda: _run(run()))


@pilot_app.command("export-batches")
def pilot_export_batches(
    snapshot_dir: Path = typer.Option(
        ...,
        "--snapshot-dir",
        help="Explicit disposable snapshot directory containing app.db and lancedb/.",
    ),
    output_dir: Path = typer.Option(
        ...,
        "--output-dir",
        help="Fresh non-existent directory where numbered batch_NNN.jsonl manifests will be written.",
    ),
    total: int = typer.Option(
        20_000,
        "--total",
        min=1,
        help="Total tracks to partition into resumable Colab batches.",
    ),
    batch_size: int = typer.Option(
        1_000,
        "--batch-size",
        min=1,
        help="Tracks per batch manifest (e.g. 500 or 1000 per Colab run).",
    ),
    max_failures: int = typer.Option(
        3,
        "--max-failures",
        min=0,
        help="Exclude tracks with index_failures >= max_failures.",
    ),
    allow_fewer: bool = typer.Option(
        False,
        "--allow-fewer",
        help="Allow fewer than --total tracks if catalog has fewer eligible rows.",
    ),
    exclude_embedded_from: Path | None = typer.Option(
        None,
        "--exclude-embedded-from",
        help="Optional disposable catalog copy whose already-embedded IDs should be skipped.",
    ),
    engine: str = typer.Option(
        "muq",
        "--engine",
        help="Embedding engine for the Colab batches ('muq', 'maest', or 'all').",
    ),
) -> None:
    """Export up to 20,000 tracks split into resumable per-session Colab batch manifests."""
    norm_engine = engine.strip().lower()
    if norm_engine not in ("muq", "maest", "all"):
        raise typer.BadParameter("--engine must be 'muq', 'maest', or 'all'")

    def _resolve() -> tuple[Path, Path, Path, Path | None]:
        r_dir, sql_path, _ = Container.pilot_resolve_storage(snapshot_dir)
        r_out_dir = Container.pilot_require_fresh_dir(
            output_dir, snapshot_dir=r_dir, label="batch output directory"
        )
        r_excl: Path | None = None
        if exclude_embedded_from is not None:
            r_excl, _, _ = Container.pilot_resolve_storage(exclude_embedded_from)
        return r_dir, sql_path, r_out_dir, r_excl

    resolved_dir, sqlite_path, resolved_out_dir, resolved_excl = _pilot_guard(_resolve)
    console.print(f"[dim]Snapshot dir:[/] {resolved_dir}", soft_wrap=True)
    console.print(f"[dim]SQLite (RO):[/]  {sqlite_path}", soft_wrap=True)
    if resolved_excl is not None:
        console.print(f"[dim]Exclude from:[/] {resolved_excl}", soft_wrap=True)
    console.print(f"[dim]Batches out:[/]  {resolved_out_dir}", soft_wrap=True)

    async def run() -> None:
        report: Any = await Container.pilot_export_batches(
            snapshot_dir=resolved_dir,
            output_dir=resolved_out_dir,
            total_limit=total,
            batch_size=batch_size,
            max_failures=max_failures,
            allow_fewer=allow_fewer,
            exclude_embedded_from=resolved_excl,
            engine=norm_engine,  # type: ignore[arg-type]
        )
        table = Table(title="Colab pilot batch export")
        table.add_column("Metric")
        table.add_column("Value", justify="right")
        table.add_row("Total selected tracks", str(report.total_selected))
        table.add_row("Batch size", str(report.batch_size))
        table.add_row("Batch count", str(report.batch_count))
        table.add_row("Excluded already embedded", str(report.excluded_already_embedded))
        table.add_row("Skipped non-public URLs", str(report.skipped_non_public_url))
        table.add_row("Batch index file", str(report.index_path))
        console.print(table)

    _pilot_guard(lambda: _run(run()))


@pilot_app.command("export-failed")
def pilot_export_failed(
    manifest: list[Path] = typer.Option(
        ...,
        "--manifest",
        help="Original frozen batch JSONL manifest(s) (repeatable).",
    ),
    results: list[Path] = typer.Option(
        ...,
        "--results",
        help="Downloaded Colab results JSON file(s) (repeatable, matched by manifest_sha256).",
    ),
    output: Path = typer.Option(
        ...,
        "--output",
        help="Explicit non-existent output path for the retry JSONL manifest.",
    ),
    exclude_embedded_from: Path | None = typer.Option(
        None,
        "--exclude-embedded-from",
        help="Optional disposable catalog copy; skips any IDs already embedded there.",
    ),
) -> None:
    """Export a retry manifest containing ONLY failed IDs from Colab result file(s)."""
    def _resolve() -> tuple[list[Path], list[Path], Path, Path | None]:
        r_mans = [p.expanduser().resolve() for p in manifest]
        r_ress = [p.expanduser().resolve() for p in results]
        Container.pilot_refuse_live_paths(*r_mans, *r_ress, label="retry export input")
        r_excl: Path | None = None
        if exclude_embedded_from is not None:
            r_excl, _, _ = Container.pilot_resolve_storage(exclude_embedded_from)
        r_out = Container.pilot_refuse_protected_output(
            output, snapshot_dir=r_excl, label="retry manifest output"
        )
        return r_mans, r_ress, r_out, r_excl

    r_mans, r_ress, resolved_out, resolved_excl = _pilot_guard(_resolve)
    console.print(f"[dim]Manifests:[/]   {len(r_mans)} file(s)", soft_wrap=True)
    console.print(f"[dim]Results:[/]     {len(r_ress)} file(s)", soft_wrap=True)
    if resolved_excl is not None:
        console.print(f"[dim]Exclude DB:[/]  {resolved_excl}", soft_wrap=True)
    console.print(f"[dim]Retry out:[/]   {resolved_out}", soft_wrap=True)

    async def run() -> None:
        report: Any = await Container.pilot_export_failed(
            manifest_paths=r_mans,
            results_paths=r_ress,
            output_path=resolved_out,
            exclude_embedded_from=resolved_excl,
        )
        if not report.written:
            console.print(
                f"[green]0 pending failed IDs to retry[/] across {report.pairs_processed} result file(s); no manifest written."
            )
            return
        table = Table(title="Colab pilot failed-ID retry export")
        table.add_column("Metric")
        table.add_column("Value", justify="right")
        table.add_row("Result files scanned", str(report.pairs_processed))
        table.add_row("Failed outcomes found", str(report.total_failed_found))
        table.add_row("Excluded already embedded", str(report.excluded_already_embedded))
        table.add_row("Retry manifest tracks", str(report.selected_count))
        table.add_row("Manifest SHA-256", str(report.manifest_sha256))
        console.print(table)

    _pilot_guard(lambda: _run(run()))


@pilot_app.command("clone-snapshot")
def pilot_clone_snapshot(
    snapshot_dir: Path = typer.Option(
        ...,
        "--snapshot-dir",
        help="Explicit disposable snapshot base containing app.db and lancedb/.",
    ),
    dest_dir: Path = typer.Option(
        ...,
        "--dest-dir",
        help="Fresh non-existent directory for the disposable catalog copy.",
    ),
) -> None:
    """Create a fresh disposable SQLite + LanceDB copy without touching base or live storage."""
    def _resolve() -> tuple[Path, Path]:
        r_snap, _, _ = Container.pilot_resolve_storage(snapshot_dir)
        r_dest = Container.pilot_require_fresh_dir(
            dest_dir, snapshot_dir=r_snap, label="disposable catalog destination"
        )
        return r_snap, r_dest

    resolved_snap, resolved_dest = _pilot_guard(_resolve)
    console.print(f"[dim]Source snapshot:[/] {resolved_snap}", soft_wrap=True)
    console.print(f"[dim]Destination:[/]     {resolved_dest}", soft_wrap=True)

    dest, sqlite_path, lancedb_path = _pilot_guard(
        lambda: Container.pilot_clone_snapshot(
            snapshot_dir=resolved_snap, dest_dir=resolved_dest
        )
    )
    console.print(f"[green]Cloned disposable catalog:[/] {dest}")
    console.print(f"[dim]SQLite:[/]  {sqlite_path}", soft_wrap=True)
    console.print(f"[dim]LanceDB:[/] {lancedb_path}", soft_wrap=True)


@pilot_app.command("verify-search")
def pilot_verify_search(
    storage_dir: Path = typer.Option(
        ...,
        "--storage-dir",
        help="Explicit disposable catalog directory containing app.db and lancedb/.",
    ),
    manifest: Path | None = typer.Option(
        None,
        "--manifest",
        help="Optional frozen JSONL manifest to scope searchability verification.",
    ),
    bpm_tolerance: float = typer.Option(
        5.0,
        "--bpm-tolerance",
        min=0.5,
        help="BPM tolerance for the filtered similarity query.",
    ),
    limit: int = typer.Option(
        10,
        "--limit",
        min=1,
        max=50,
        help="Number of similarity matches to retrieve.",
    ),
) -> None:
    """Verify imported tracks are locally searchable with the network completely off."""
    def _resolve() -> tuple[Path, Path, Path, Path | None]:
        r_dir, sql_path, ldb_path = Container.pilot_resolve_storage(storage_dir)
        r_man: Path | None = None
        if manifest is not None:
            r_man = manifest.expanduser().resolve()
            Container.pilot_refuse_live_paths(r_man, label="manifest")
        return r_dir, sql_path, ldb_path, r_man

    resolved_dir, sqlite_path, lancedb_path, resolved_manifest = _pilot_guard(_resolve)
    console.print(f"[dim]SQLite (RO):[/]  {sqlite_path}", soft_wrap=True)
    console.print(f"[dim]LanceDB (RO):[/] {lancedb_path}", soft_wrap=True)
    if resolved_manifest is not None:
        console.print(f"[dim]Manifest:[/]     {resolved_manifest}", soft_wrap=True)

    async def run() -> None:
        report: Any = await Container.pilot_verify_search(
            storage_dir=resolved_dir,
            manifest_path=resolved_manifest,
            bpm_tolerance=bpm_tolerance,
            limit=limit,
        )
        _print_search_verification_report(report)

    _pilot_guard(lambda: _run(run()))


@pilot_app.command("import")
def pilot_import(
    manifest: Path = typer.Option(
        ...,
        "--manifest",
        help="Frozen JSONL manifest used by the remote worker.",
    ),
    results: Path = typer.Option(
        ...,
        "--results",
        help="Downloaded Colab results JSON file.",
    ),
    storage_dir: Path = typer.Option(
        ...,
        "--storage-dir",
        help="Explicit disposable storage directory containing app.db and lancedb/.",
    ),
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Apply validated results to SQLite + LanceDB (defaults to read-only dry-run).",
    ),
    verify_search: bool = typer.Option(
        False,
        "--verify-search",
        help="After --apply, run offline local similarity + BPM-filtered search verification.",
    ),
    batch_size: int = typer.Option(
        16,
        "--batch-size",
        min=1,
        max=500,
        help="Repository upsert batch size.",
    ),
) -> None:
    """Validate and optionally import Colab results into an explicit disposable catalog."""
    def _resolve() -> tuple[Path, Path, Path, Path, Path]:
        r_dir, sql_path, ldb_path = Container.pilot_resolve_storage(storage_dir)
        r_man = manifest.expanduser().resolve()
        r_res = results.expanduser().resolve()
        Container.pilot_refuse_live_paths(r_man, r_res, label="pilot file")
        return r_dir, sql_path, ldb_path, r_man, r_res

    resolved_dir, sqlite_path, lancedb_path, resolved_manifest, resolved_results = (
        _pilot_guard(_resolve)
    )

    console.print(f"[dim]Manifest:[/] {resolved_manifest}", soft_wrap=True)
    console.print(f"[dim]Results:[/]  {resolved_results}", soft_wrap=True)
    console.print(f"[dim]SQLite:[/]   {sqlite_path}", soft_wrap=True)
    console.print(f"[dim]LanceDB:[/]  {lancedb_path}", soft_wrap=True)

    async def run() -> None:
        report: Any = await Container.pilot_import_results(
            manifest_path=resolved_manifest,
            results_path=resolved_results,
            storage_dir=resolved_dir,
            apply=apply,
            batch_size=batch_size,
        )
        mode_label = "Apply" if not report.dry_run else "Dry-run"
        table = Table(title=f"Colab pilot import ({mode_label})")
        table.add_column("Metric")
        table.add_column("Value", justify="right")
        table.add_row("Mode", "apply" if not report.dry_run else "dry-run")
        table.add_row("Manifest SHA-256", report.manifest_sha256)
        table.add_row("Requested tracks", str(report.requested_count))
        table.add_row("Valid ok outcomes", str(report.ok_outcomes))
        table.add_row("Error outcomes", str(report.error_outcomes))
        table.add_row("Already embedded (skipped)", str(report.already_embedded))
        table.add_row("Newly committed", str(report.newly_committed))
        table.add_row("Remote failed (retry untouched)", str(report.remote_failed_reported))
        table.add_row("Embedded before", str(report.embedded_before))
        table.add_row("Embedded after", str(report.embedded_after))
        table.add_row("Home upload (manifest)", _fmt_size(report.manifest_bytes))
        table.add_row("Home download (results)", _fmt_size(report.results_bytes))
        table.add_row("Total home transfer", _fmt_size(report.total_transfer_bytes))
        if report.transfer_mb_per_1k_imported is not None:
            table.add_row(
                "Home transfer / 1,000 imported",
                f"{report.transfer_mb_per_1k_imported:.2f} MiB",
            )
        elif report.dry_run and report.projected_transfer_mb_per_1k_ok is not None:
            table.add_row(
                "Home transfer / 1,000 ok (dry-run est.)",
                f"{report.projected_transfer_mb_per_1k_ok:.2f} MiB",
            )
        else:
            table.add_row("Home transfer / 1,000 imported", "N/A (0 newly committed)")
        console.print(table)
        if report.dry_run:
            console.print(
                "[yellow]Dry-run only - validation passed, no rows written.[/] "
                "Re-run with `--apply` to persist changes."
            )
        elif verify_search:
            s_report = await Container.pilot_verify_search(
                storage_dir=resolved_dir,
                manifest_path=resolved_manifest,
            )
            _print_search_verification_report(s_report)

    _pilot_guard(lambda: _run(run()))


@pilot_app.command("record-timings")
def pilot_record_timings(
    output: Path = typer.Option(
        ...,
        "--output",
        help="Explicit JSON path to save continuous Connect-to-download stopwatch timing.",
    ),
    colab_elapsed_seconds: float | None = typer.Option(
        None,
        "--colab-elapsed-seconds",
        min=0.0,
        help="Continuous wall-clock seconds from opening/connecting Colab until result download finished.",
    ),
) -> None:
    """Save continuous Colab Connect-to-download stopwatch time for `dig pilot compare`."""
    def _resolve() -> Path:
        return Container.pilot_refuse_protected_output(output, label="timings output")

    resolved_out = _pilot_guard(_resolve)
    console.print(f"[dim]Timings file:[/] {resolved_out}", soft_wrap=True)

    elapsed_s = (
        colab_elapsed_seconds
        if colab_elapsed_seconds is not None
        else float(
            typer.prompt(
                "Continuous Colab Connect-to-download elapsed seconds",
                default=0.0,
            )
        )
    )
    if elapsed_s < 0.0:
        console.print("[red]Error:[/] colab_elapsed_seconds must not be negative")
        raise typer.Exit(1)

    payload: dict[str, Any] = {
        "colab_elapsed_seconds": round(float(elapsed_s), 3),
    }

    def _write_timings() -> None:
        resolved_out.parent.mkdir(parents=True, exist_ok=True)
        resolved_out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    _pilot_guard(_write_timings)
    console.print(f"[green]Saved manual timing:[/] {payload}")


@pilot_app.command("compare")
def pilot_compare(
    manifest: Path = typer.Option(
        ...,
        "--manifest",
        help="Frozen JSONL manifest (used by both Copy A and Copy B).",
    ),
    results: Path = typer.Option(
        ...,
        "--results",
        help="Downloaded Colab results JSON file.",
    ),
    snapshot_dir: Path = typer.Option(
        ...,
        "--snapshot-dir",
        help="Explicit read-only snapshot base containing app.db and lancedb/.",
    ),
    work_dir: Path = typer.Option(
        ...,
        "--work-dir",
        help="Fresh non-existent disposable directory for copy_a_local and copy_b_colab.",
    ),
    colab_elapsed_seconds: float | None = typer.Option(
        None,
        "--colab-elapsed-seconds",
        min=0.0,
        help="Continuous wall-clock seconds from Colab Connect through result download finishing.",
    ),
    timings_file: Path | None = typer.Option(
        None,
        "--timings-file",
        help="Optional JSON file produced by `dig pilot record-timings`.",
    ),
) -> None:
    """Run matched 500-track Copy A (local) vs Copy B (Colab import) benchmark and parity check."""
    def _resolve() -> tuple[Path, Path, Path, Path, Path, Path]:
        r_man = manifest.expanduser().resolve()
        r_res = results.expanduser().resolve()
        r_snap, s_sql, s_ldb = Container.pilot_resolve_storage(snapshot_dir)
        Container.pilot_refuse_live_paths(r_man, r_res, label="benchmark input")
        r_work = Container.pilot_require_fresh_dir(
            work_dir, snapshot_dir=r_snap, label="work directory"
        )
        return r_man, r_res, r_snap, s_sql, s_ldb, r_work

    (
        resolved_manifest,
        resolved_results,
        resolved_snapshot,
        snap_sqlite,
        snap_lancedb,
        resolved_work,
    ) = _pilot_guard(_resolve)

    elapsed_s: float | None = None
    if timings_file is not None:
        resolved_timings = _pilot_guard(
            lambda: (
                Container.pilot_refuse_live_paths(
                    timings_file.expanduser().resolve(), label="timings file"
                )
                or timings_file.expanduser().resolve()
            )
        )
        console.print(f"[dim]Timings file:[/] {resolved_timings}", soft_wrap=True)
        raw_t = _pilot_guard(
            lambda: json.loads(resolved_timings.read_text(encoding="utf-8"))
        )
        if raw_t.get("colab_elapsed_seconds") is not None:
            elapsed_s = float(raw_t["colab_elapsed_seconds"])

    if colab_elapsed_seconds is not None:
        elapsed_s = colab_elapsed_seconds

    console.print(f"[dim]Manifest:[/]     {resolved_manifest}", soft_wrap=True)
    console.print(f"[dim]Results:[/]      {resolved_results}", soft_wrap=True)
    console.print(f"[dim]Snapshot SQL:[/] {snap_sqlite}", soft_wrap=True)
    console.print(f"[dim]Snapshot LDB:[/] {snap_lancedb}", soft_wrap=True)
    console.print(f"[dim]Work Copy A:[/]  {resolved_work / 'copy_a_local'}", soft_wrap=True)
    console.print(f"[dim]Work Copy B:[/]  {resolved_work / 'copy_b_colab'}", soft_wrap=True)

    async def run() -> None:
        report: dict[str, Any] = await Container.pilot_compare_benchmark(
            manifest_path=resolved_manifest,
            results_path=resolved_results,
            snapshot_dir=resolved_snapshot,
            work_dir=resolved_work,
            colab_elapsed_seconds=elapsed_s,
        )
        _print_compare_report(report)

    _pilot_guard(lambda: _run(run()))


def _print_compare_report(report: dict[str, Any]) -> None:
    a = report["local_copy_a"]
    b = report["colab_copy_b"]
    t_table = Table(title="Matched Benchmark: Local (Copy A) vs Colab (Copy B)")
    t_table.add_column("Metric")
    t_table.add_column("Local (Copy A)", justify="right")
    t_table.add_column("Colab (Copy B)", justify="right")
    for label, key in (
        ("Attempted", "attempted"),
        ("Failed", "failed"),
        ("Newly committed", "newly_committed"),
        ("Newly searchable", "newly_searchable"),
        ("Processing-only (s)", "processing_seconds"),
        ("Processing-only (tracks/min)", "processing_tracks_per_min"),
        ("End-to-end (s)", "e2e_seconds"),
        ("End-to-end searchable (tracks/min)", "e2e_searchable_tracks_per_min"),
    ):
        t_table.add_row(label, str(a[key]), str(b[key]))
    console.print(t_table)

    bd = report["colab_timing_breakdown_seconds"]
    bd_table = Table(title="Colab End-to-End Timing (Summed Once)")
    bd_table.add_column("Component")
    bd_table.add_column("Seconds", justify="right")
    for stage_key, label in (
        ("colab_connect_to_download", "1. Colab Connect-to-download (continuous)"),
        ("local_validate_and_import", "2. Local validate & import"),
        ("local_search_verification", "3. Local search verification"),
        ("total_end_to_end", "Total End-to-End"),
    ):
        bd_table.add_row(label, f"{bd[stage_key]:.3f}")
    console.print(bd_table)
    if not bd["manual_stopwatch_supplied"]:
        console.print(
            "[yellow]Note:[/] No `--colab-elapsed-seconds` / `--timings-file` supplied; "
            "component 1 used remote stage sum (setup + upload + processing) as diagnostic lower bound."
        )

    diag = report["colab_stage_diagnostics_seconds"]
    diag_table = Table(title="Colab Stage Diagnostics (Not Double-Counted)")
    diag_table.add_column("Diagnostic")
    diag_table.add_column("Seconds", justify="right")
    for d_key, label in (
        ("colab_setup_and_model_load", "Setup + model load"),
        ("colab_manifest_upload_wait", "Manifest upload wait"),
        ("colab_processing", "Worker processing (500 previews)"),
        ("colab_embed_call", "Model embed calls"),
    ):
        diag_table.add_row(label, f"{diag[d_key]:.3f}")
    if diag["untimed_connect_and_download_overhead"] is not None:
        diag_table.add_row(
            "Connect + download overhead (derived)",
            f"{diag['untimed_connect_and_download_overhead']:.3f}",
        )
    console.print(diag_table)

    p = report["paired_comparison"]
    cos = p["embedding_cosine"]
    bpm = p["bpm"]
    key_cmp = p["camelot_key"]
    p_table = Table(title=f"Paired Parity ({p['common_succeeded_count']} common tracks)")
    p_table.add_column("Check")
    p_table.add_column("Summary")
    p_table.add_row(
        "Embedding cosine",
        f"min={cos['min']} p5={cos['p5']} median={cos['median']} mean={cos['mean']} (<0.99: {cos['below_0_99_count']})",
    )
    p_table.add_row(
        "BPM diff",
        f"both={bpm['both_present']} <=0.5={bpm['within_0_5_bpm']} <=1.0={bpm['within_1_0_bpm']} max_diff={bpm['max_abs_diff']}",
    )
    p_table.add_row(
        "Camelot key",
        f"both={key_cmp['both_present']} exact={key_cmp['exact_agreement_pct']}% harmonic={key_cmp['harmonic_agreement_pct']}%",
    )
    console.print(p_table)

    for side_label, sv in (
        ("Local Copy A", a["search_verification"]),
        ("Colab Copy B", b["search_verification"]),
    ):
        console.print(
            f"[cyan]{side_label} search verify:[/] ref={sv['reference_track_id']} "
            f"(BPM={sv['reference_bpm']}) sim_hits={sv['similarity_hits']} "
            f"bpm_hits={sv['bpm_filtered_hits']} (±{sv['bpm_tolerance']} valid={sv['bpm_filter_all_valid']})"
        )

    if cos["worst_discrepancies"]:
        console.print(f"[dim]Worst cosine pairs:[/] {cos['worst_discrepancies']}")
    if bpm["worst_discrepancies"]:
        console.print(f"[dim]Worst BPM diffs:[/] {bpm['worst_discrepancies']}")
    if key_cmp["worst_discrepancies"]:
        console.print(f"[dim]Key discrepancies (sample):[/] {key_cmp['worst_discrepancies'][:5]}")
    console.print(f"[green]Full report written to:[/] {report['report_path']}")


@pilot_app.command("discard")
def pilot_discard(
    export_id: str = typer.Argument(..., help="Active/partial Colab export ID to discard."),
    storage_dir: Path = typer.Option(
        ...,
        "--storage-dir",
        help="Explicit disposable catalog directory containing app.db and lancedb/.",
    ),
) -> None:
    """Explicitly discard an active/partial Colab export in disposable storage."""
    resolved_dir, sqlite_path, lancedb_path = _pilot_guard(
        lambda: Container.pilot_resolve_storage(storage_dir)
    )
    settings = Settings.from_env().replace(
        storage_dir=resolved_dir,
        sqlite_path=sqlite_path,
        lancedb_path=lancedb_path,
    )

    async def _exec() -> None:
        async with Container(settings) as container:
            assert container.catalog_write_lock is not None
            assert container.colab_work_tracker is not None
            async with container.catalog_write_lock.acquire("pilot_discard"):
                discarded = await container.colab_work_tracker.discard_export(export_id)
            if not discarded:
                console.print(f"[red]Colab export '{export_id}' not found.[/]")
                raise typer.Exit(1)
            console.print(f"[green]Discarded Colab export {export_id}.[/]")

    _pilot_guard(lambda: _run(_exec()))


