"""CLI commands for indexing, local import, repair, and seed/metadata pipelines."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import typer
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from container import Container, Settings
from domain.errors import IndexRunAbortedError
from domain.interfaces.repositories import (
    CatalogWriteBusyError,
    DirtyCleanupRecoveryError,
)
from domain.use_cases import (
    DEFAULT_TECHNO_TERMS,
)

from .shared import _format_memory, _print_seed_result, _run, app, console


@app.command("index")
def index(
    limit: int = typer.Option(
        500,
        "--limit",
        min=0,
        help="Maximum tracks to index in this run (0 = all pending).",
    ),
    batch_size: str | None = typer.Option(
        None,
        "--batch-size",
        help="MuQ-MuLan 10 s window batch size (positive integer, or 'auto' for default 8).",
    ),
    track_batch_size: int | None = typer.Option(
        None,
        "--track-batch-size",
        min=1,
        help="Tracks per pipeline batch/commit (default 16).",
    ),
    workers: int | None = typer.Option(
        None,
        "--workers",
        min=1,
        help="Bounded CPU analysis workers (default 6; no clamping).",
    ),
    download_concurrency: int | None = typer.Option(
        None,
        "--download-concurrency",
        min=1,
        help="Concurrent preview download/FFmpeg decode slots (default 16).",
    ),
    retry_failed: bool = typer.Option(
        False,
        "--retry-failed",
        help="Re-queue tracks that failed on earlier runs (ignore failure counts).",
    ),
    reindex: bool = typer.Option(
        False,
        "--reindex",
        help="Re-embed tracks that already have embeddings (after ML changes).",
    ),
    upgrade_local: bool = typer.Option(
        False,
        "--upgrade-local",
        help="Re-embed local/downloaded tracks lacking 3-zone local_core embeddings.",
    ),
    maest_backfill: bool = typer.Option(
        False,
        "--maest-backfill",
        help="Backfill Discogs-MAEST 519-style embeddings only (skip OpenMuQ/CPU features).",
    ),
    muq_backfill: bool = typer.Option(
        False,
        "--muq-backfill",
        help="Backfill OpenMuQ embeddings (MuQ-MuLan 512d + MuQ-large 1024d) only (skip MAEST/CPU features).",
    ),
    turbo: bool = typer.Option(
        False,
        "--turbo",
        help="High-throughput preset: 8 workers, MuQ-MuLan batch 8, track batch 32, "
        "24 concurrent downloads.",
    ),
    electronic_only: bool = typer.Option(
        False,
        "--electronic-only/--all-genres",
        help="Restrict preview indexing to electronic/club genres (default: all genres).",
    ),
    min_year: int | None = typer.Option(
        None,
        "--min-year",
        help="Only index tracks released in or after this year.",
    ),
    allow_missing_genre: bool = typer.Option(
        True,
        "--allow-missing-genre/--no-allow-missing-genre",
        help="Include tracks with missing genre metadata (default: include).",
    ),
    allowed_genres: str | None = typer.Option(
        None,
        "--allowed-genres",
        help="Comma-separated genre tokens to allow during indexing.",
    ),
    artists: str | None = typer.Option(
        None,
        "--artists",
        help="Comma-separated artist names to scope indexing to.",
    ),
    liked_only: bool = typer.Option(
        False,
        "--liked-only",
        help="Only index pending tracks belonging to liked artists.",
    ),
    prioritize_liked: bool = typer.Option(
        False,
        "--prioritize-liked",
        help="Order liked artists' tracks ahead of the remaining backlog.",
    ),
    track_ids: str | None = typer.Option(
        None,
        "--track-ids",
        help="Comma-separated track IDs to scope indexing to.",
    ),
) -> None:
    """Download previews, extract BPM/key, embed with OpenMuQ + Discogs-MAEST, and persist."""
    overrides: dict[str, Any] = {}
    if turbo:
        overrides.update(
            {
                "cpu_workers": 8,
                "muq_mulan_batch_size": 8,
                "track_batch_size": 32,
                "preview_concurrency": 24,
                "index_queue_maxsize": 128,
            }
        )

    if batch_size is not None:
        raw_bs = batch_size.strip().lower()
        if raw_bs == "" or raw_bs == "auto":
            pass  # Coerce "" / "auto" -> None (uses settings.muq_mulan_batch_size).
        else:
            try:
                parsed_bs = int(raw_bs)
            except ValueError as exc:
                raise typer.BadParameter(
                    "--batch-size must be a positive integer or 'auto'"
                ) from exc
            if parsed_bs < 1:
                raise typer.BadParameter("--batch-size must be at least 1")
            overrides["muq_mulan_batch_size"] = parsed_bs
    if track_batch_size is not None:
        overrides["track_batch_size"] = track_batch_size
    if workers is not None:
        overrides["cpu_workers"] = workers
    if download_concurrency is not None:
        overrides["preview_concurrency"] = download_concurrency

    base_settings = Settings.from_env()
    settings = base_settings.replace(**overrides) if overrides else base_settings
    parsed_allowed_genres = (
        tuple(dict.fromkeys(p.strip() for p in allowed_genres.split(",") if p.strip()))
        if allowed_genres
        else None
    )
    parsed_artists = (
        tuple(dict.fromkeys(p.strip() for p in artists.split(",") if p.strip()))
        if artists
        else ()
    )
    parsed_track_ids: tuple[str, ...] = ()
    if track_ids is not None:
        parsed_track_ids = tuple(
            dict.fromkeys(p.strip() for p in track_ids.split(",") if p.strip())
        )
        if not parsed_track_ids:
            raise typer.BadParameter(
                "--track-ids must contain at least one track ID"
            )

    if maest_backfill and muq_backfill:
        raise typer.BadParameter(
            "--muq-backfill cannot be combined with --maest-backfill"
        )
    if maest_backfill and (
        parsed_artists or liked_only or prioritize_liked or upgrade_local or reindex
    ):
        raise typer.BadParameter(
            "--maest-backfill cannot be combined with --artists, --liked-only, "
            "--prioritize-liked, --upgrade-local, or --reindex"
        )
    if muq_backfill and (
        parsed_artists or liked_only or prioritize_liked or upgrade_local or reindex
    ):
        raise typer.BadParameter(
            "--muq-backfill cannot be combined with --artists, --liked-only, "
            "--prioritize-liked, --upgrade-local, or --reindex"
        )

    async def run() -> None:
        async with Container(settings) as container:
            assert container.index_catalog is not None
            assert container.track_repository is not None
            assert container.hardware_probe is not None
            max_failures_val = 10**9 if retry_failed else 3
            if parsed_track_ids:
                total_estimate = len(parsed_track_ids)
            elif muq_backfill:
                total_estimate = await container.track_repository.count_muq_pending(
                    max_failures=max_failures_val
                )
            elif maest_backfill:
                total_estimate = await container.track_repository.count_maest_pending(
                    max_failures=max_failures_val
                )
            elif parsed_artists or liked_only or upgrade_local or reindex:
                liked_keys = (
                    await container.liked_artist_repository.get_liked_keys()
                    if (liked_only or prioritize_liked)
                    and getattr(container, "liked_artist_repository", None) is not None
                    else frozenset()
                )
                preview = await container.track_repository.preview_index_queue(
                    limit=limit or 10**9,
                    max_failures=max_failures_val,
                    reindex=reindex,
                    local_upgrade_only=upgrade_local,
                    artists=parsed_artists,
                    liked_only=liked_only,
                    prioritize_liked=prioritize_liked,
                    liked_artist_keys=liked_keys,
                    min_year=min_year,
                    allowed_genres=parsed_allowed_genres,
                    electronic_only=electronic_only,
                    allow_missing_genre=allow_missing_genre,
                )
                total_estimate = preview.total_tracks
            else:
                total_estimate = await container.track_repository.count_indexable_pending(
                    max_failures=max_failures_val,
                    min_year=min_year,
                    allowed_genres=parsed_allowed_genres,
                    electronic_only=electronic_only,
                    allow_missing_genre=allow_missing_genre,
                )
            total = min(total_estimate, limit) if limit else total_estimate
            # Warm the ffmpeg/torch caches so per-tick probes stay cheap.
            await asyncio.to_thread(container.hardware_probe.probe)

            progress = Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                TextColumn("{task.fields[speed]}"),
                TextColumn("{task.fields[failed]}"),
                TextColumn("{task.fields[memory]}"),
                TimeElapsedColumn(),
                console=console,
            )
            start = time.monotonic()
            with progress:
                task = progress.add_task(
                    "Indexing", total=total, speed="", failed="", memory=""
                )

                def on_progress(event: Any) -> None:
                    elapsed = max(time.monotonic() - start, 1e-6)
                    tpm = getattr(event, "tracks_per_minute", None)
                    if tpm is None:
                        tpm = event.processed / elapsed * 60.0
                    in_wait = float(getattr(event, "input_wait_seconds", 0.0))
                    progress.update(
                        task,
                        completed=event.processed,
                        description="[cyan]Indexing previews[/]",
                        speed=f"[blue]{tpm:.0f} tracks/min · wait {in_wait:.1f}s[/]",
                        failed=f"[red]failed: {event.failed}[/]"
                        if event.failed
                        else "",
                        memory=_format_memory(container.hardware_probe),
                    )

                assert container.catalog_write_lock is not None
                selective_kwargs: dict[str, Any] = {}
                if parsed_track_ids:
                    selective_kwargs["track_ids"] = parsed_track_ids
                if parsed_artists:
                    selective_kwargs["artists"] = parsed_artists
                if liked_only:
                    selective_kwargs["liked_only"] = True
                if prioritize_liked:
                    selective_kwargs["prioritize_liked"] = True
                if upgrade_local:
                    selective_kwargs["local_upgrade_only"] = True
                if maest_backfill:
                    selective_kwargs["maest_backfill_only"] = True
                if muq_backfill:
                    selective_kwargs["muq_backfill_only"] = True
                try:
                    async with container.catalog_write_lock.acquire("index"):
                        result = await container.index_catalog.execute(
                            # `--limit 0` means "no cap": translate to a huge number.
                            limit=limit or 10**9,
                            batch_size=container.settings.track_batch_size,
                            # `--retry-failed` re-queues tracks regardless of how many
                            # times they have failed before (transient-bug recovery).
                            max_failures=10**9 if retry_failed else 3,
                            reindex=reindex,
                            min_year=min_year,
                            allowed_genres=parsed_allowed_genres,
                            electronic_only=electronic_only,
                            allow_missing_genre=allow_missing_genre,
                            progress=on_progress,
                            **selective_kwargs,
                        )
                except IndexRunAbortedError as exc:
                    console.print(f"[red]Index run aborted:[/] {exc}")
                    raise typer.Exit(code=1) from exc

            table = Table(title="Index run")
            table.add_column("Metric")
            table.add_column("Value", justify="right")
            table.add_row("Tracks indexed", str(result.processed))
            table.add_row("Tracks failed", str(result.failed))
            table.add_row("Embedded total", str(result.embedded_total))
            table.add_row("Committed (tracks/min)", f"{result.tracks_per_minute:.1f}")
            table.add_row("Elapsed (s)", f"{result.elapsed_seconds:.2f}")
            table.add_row("Cold start (s)", f"{result.cold_start_seconds:.2f}")
            table.add_row("Input wait (s)", f"{result.input_wait_seconds:.2f}")
            table.add_row("Embed call (incl. preproc, s)", f"{result.embed_call_seconds:.2f}")
            table.add_row("Persist blocked (s)", f"{result.persist_seconds:.2f}")
            table.add_row(
                "Workers / Downloads",
                f"{result.effective_cpu_workers} CPU / {result.effective_decode_workers} dl",
            )
            table.add_row(
                "OOM retries / CPU fallback",
                f"{result.oom_retries} / {result.cpu_fallbacks}",
            )
            console.print(table)

    _run(run())


@app.command("import-local")
def import_local(
    folder_path: Path = typer.Argument(
        ...,
        help="Path to local folder containing audio files.",
    ),
    recursive: bool = typer.Option(
        True,
        "--recursive/--no-recursive",
        help="Recursively scan subfolders for audio files.",
    ),
    batch_size: int = typer.Option(
        16,
        "--batch-size",
        min=1,
        max=48,
        help="GPU micro-batch size for OpenMuQ embeddings.",
    ),
    reindex: bool = typer.Option(
        False,
        "--reindex",
        help="Re-embed already embedded local tracks.",
    ),
    seed_artists: bool = typer.Option(
        True,
        "--seed-artists/--no-seed-artists",
        help="Seed unique artists into discovery at priority 1.0.",
    ),
) -> None:
    """Scan local audio folder, decode middle windows, embed, and seed artists."""

    async def run() -> None:
        async with Container() as container:
            assert container.import_local_library is not None

            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                console=console,
            ) as progress:
                task = progress.add_task("Importing local library", total=None)

                def on_progress(event: Any) -> None:
                    desc = f"[cyan]{event.stage}[/]"
                    if event.message:
                        desc = f"[cyan]{event.stage}[/] {event.message}"
                    progress.update(
                        task,
                        total=event.total,
                        completed=event.completed,
                        description=desc,
                    )

                assert container.catalog_write_lock is not None
                async with container.catalog_write_lock.acquire("import_local"):
                    result = await container.import_local_library.execute(
                        folder_path,
                        recursive=recursive,
                        batch_size=batch_size,
                        reindex=reindex,
                        seed_artists=seed_artists,
                        progress=on_progress,
                    )

            table = Table(title="Local library import")
            table.add_column("Metric")
            table.add_column("Value", justify="right")
            table.add_row("Files scanned", str(result.scanned))
            table.add_row("Tracks imported", str(result.imported))
            table.add_row("Tracks embedded", str(result.embedded))
            table.add_row("Tracks failed", str(result.failed))
            table.add_row("Artists seeded", str(result.artists_seeded))
            console.print(table)

    _run(run())


@app.command("reset-embeddings")
def reset_embeddings(
    force: bool = typer.Option(
        False,
        "--force",
        help="Skip the confirmation prompt.",
    ),
    engine: str = typer.Option(
        "all",
        "--engine",
        help="Embedding engine to reset ('all', 'maest', or 'muq').",
    ),
) -> None:
    """Drop stored embeddings for the chosen engine so `dig index` can re-embed cleanly."""
    norm_engine = engine.strip().lower()
    if norm_engine not in ("all", "maest", "muq"):
        raise typer.BadParameter("--engine must be 'all', 'maest', or 'muq'")
    check_engines: tuple[str, ...] | None
    if norm_engine == "muq":
        check_engines = ("muq", "all")
    elif norm_engine == "maest":
        check_engines = ("maest", "all")
    else:
        check_engines = None

    async def run() -> None:
        async with Container() as container:
            assert container.track_repository is not None
            if norm_engine == "muq":
                embedded = await container.track_repository.count_muq_any_embedded()
            elif norm_engine == "maest":
                embedded = await container.track_repository.count_maest_embedded()
            else:
                embedded = await container.track_repository.count_embedded()
            if embedded == 0:
                console.print(
                    f"No {norm_engine} embeddings stored - nothing to reset."
                )
                return
            if not force:
                confirmed = typer.confirm(
                    f"Delete {embedded} stored {norm_engine} embedding(s)? Track metadata is kept."
                )
                if not confirmed:
                    raise typer.Abort()
            assert container.catalog_write_lock is not None
            async with container.catalog_write_lock.acquire("reset_embeddings"):
                if container.colab_work_tracker is not None:
                    outstanding = (
                        await container.colab_work_tracker.list_outstanding_track_ids(
                            engines=check_engines  # type: ignore[arg-type]
                        )
                    )
                    if outstanding:
                        console.print(
                            "[red]Cannot reset embeddings while a Colab export is active or partial.[/]"
                        )
                        raise typer.Exit(1)
                cleared = await container.track_repository.reset_embeddings(
                    engine=norm_engine  # type: ignore[arg-type]
                )
            console.print(
                f"[green]Cleared {cleared} {norm_engine} embedding(s).[/] "
                "Run `dig index` to re-embed the catalog."
            )

    _run(run())


@app.command("purge-legacy-clap-vectors")
def purge_legacy_clap_vectors(
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Delete obsolete legacy CLAP LanceDB tables (defaults to dry-run).",
    ),
    storage_dir: Path | None = typer.Option(
        None,
        "--storage-dir",
        help="Override storage directory containing app.db and lancedb/.",
    ),
) -> None:
    """Report or delete obsolete legacy CLAP LanceDB tables (`track_vectors`, `set_vectors`)."""
    settings = Settings.from_env()
    if storage_dir is not None:
        resolved_dir = storage_dir.expanduser().resolve()
        settings = settings.replace(
            storage_dir=resolved_dir,
            sqlite_path=resolved_dir / "app.db",
            lancedb_path=resolved_dir / "lancedb",
        )

    async def run_purge() -> None:
        try:
            rows, total_bytes = await Container.purge_legacy_clap_vectors(
                settings, apply=apply
            )
        except CatalogWriteBusyError as exc:
            console.print(
                f"[red]Catalog is busy — stop any running server or CLI job and retry.[/] ({exc})"
            )
            raise typer.Exit(1) from exc
        except DirtyCleanupRecoveryError as exc:
            console.print(
                f"[red]Cannot purge while interrupted cleanup requires recovery:[/] {exc}"
            )
            raise typer.Exit(1) from exc
        except OSError as exc:
            console.print(f"[red]Failed to remove legacy CLAP LanceDB table:[/] {exc}")
            raise typer.Exit(1) from exc
        if not rows:
            console.print("No legacy CLAP LanceDB tables found.")
            return

        table = Table(
            title=f"Legacy CLAP LanceDB tables ({'Apply' if apply else 'Dry-run'})"
        )
        table.add_column("Table")
        table.add_column("Rows", justify="right")
        table.add_column("Size (MiB)", justify="right")
        for name, row_count, size_bytes in rows:
            table.add_row(
                name,
                str(row_count) if row_count is not None else "?",
                f"{size_bytes / (1024 * 1024):.2f}",
            )
        console.print(table)

        if not apply:
            console.print(
                "[yellow]Dry-run only - no files deleted.[/] "
                "Re-run with `--apply` to remove obsolete CLAP vector tables."
            )
            return

        console.print(
            f"[green]Removed {len(rows)} legacy CLAP table(s), reclaiming "
            f"{total_bytes / (1024 * 1024):.2f} MiB.[/]"
        )

    _run(run_purge())


@app.command("repair-features")
def repair_features(
    apply: bool = typer.Option(
        False,
        "--apply",
        help="Write repaired BPM/key values to SQLite (defaults to dry-run).",
    ),
    batch_size: int = typer.Option(
        500,
        "--batch-size",
        min=1,
        max=5000,
        help="Maximum tracks processed per bounded batch.",
    ),
    storage_dir: Path | None = typer.Option(
        None,
        "--storage-dir",
        help="Override storage directory containing app.db and lancedb/.",
    ),
) -> None:
    """Backfill missing SQLite BPM/key on indexed tracks from LanceDB metadata."""

    settings = Settings.from_env()
    if storage_dir is not None:
        resolved_dir = storage_dir.expanduser().resolve()
        settings = settings.replace(
            storage_dir=resolved_dir,
            sqlite_path=resolved_dir / "app.db",
            lancedb_path=resolved_dir / "lancedb",
        )

    console.print(f"[dim]SQLite:[/]  {settings.sqlite_path}", soft_wrap=True)
    console.print(f"[dim]LanceDB:[/] {settings.lancedb_path}", soft_wrap=True)

    async def run() -> None:
        async with Container.open_track_repository(
            settings,
            read_only=not apply,
            acquire_write_lock=apply,
            lock_operation="repair_features",
        ) as track_repository:
            result = await track_repository.repair_missing_audio_features(
                apply=apply,
                batch_size=batch_size,
            )

        mode_label = "Apply" if not result.dry_run else "Dry-run"
        table = Table(title=f"Repair features ({mode_label})")
        table.add_column("Metric")
        table.add_column("Value", justify="right")
        table.add_row("Mode", "apply" if not result.dry_run else "dry-run")
        table.add_row("Rows scanned", str(result.scanned))
        table.add_row(
            "Rows repaired" if not result.dry_run else "Rows repairable",
            str(result.repaired),
        )
        table.add_row("BPM filled", str(result.bpm_filled))
        table.add_row("Camelot key filled", str(result.key_filled))
        table.add_row("Skipped (unrecoverable)", str(result.skipped_unrecoverable))
        table.add_row("Batches processed", str(result.batches))
        console.print(table)
        if result.dry_run and result.repaired > 0:
            console.print(
                "[yellow]Dry-run only - no rows written.[/] "
                "Re-run with `--apply` to persist changes."
            )

    _run(run())


@app.command("seed-crawl")
def seed_crawl(
    electronic_limit: int = typer.Option(
        1000,
        "--electronic-limit",
        min=0,
        help="Maximum electronic/club seeds to discover.",
    ),
    general_limit: int = typer.Option(
        300,
        "--general-limit",
        min=0,
        help="Maximum general-genre seeds to discover.",
    ),
    max_depth: int | None = typer.Option(
        None,
        "--max-depth",
        min=0,
        help="Deezer related-artist BFS depth (defaults to SEED_CRAWL_MAX_DEPTH).",
    ),
    use_local_seeds: bool = typer.Option(
        False,
        "--use-local-seeds",
        help="Use artists discovered from local library as crawl roots.",
    ),
    use_liked_seeds: bool = typer.Option(
        False,
        "--use-liked-seeds",
        help="Use liked artists as priority crawl roots.",
    ),
) -> None:
    """Populate seed_artists from Deezer's related-artist graph and charts."""

    async def run() -> None:
        async with Container() as container:
            assert container.build_seed_list is not None
            total = electronic_limit + general_limit
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                console=console,
            ) as progress:
                task = progress.add_task("Crawling Deezer", total=total)

                def on_progress(event: Any) -> None:
                    desc = f"[cyan]{event.stage}[/]"
                    if event.name:
                        desc = f"[cyan]{event.stage}[/] {event.name}"
                    progress.update(
                        task,
                        completed=event.found,
                        description=desc,
                    )

                effective_depth = (
                    max_depth
                    if max_depth is not None
                    else container.settings.seed_crawl_max_depth
                )
                assert container.catalog_write_lock is not None
                async with container.catalog_write_lock.acquire("seed_crawl"):
                    result = await container.build_seed_list.execute(
                        electronic_limit=electronic_limit,
                        general_limit=general_limit,
                        max_depth=effective_depth,
                        use_deezer=True,
                        progress=on_progress,
                        use_local_seeds=use_local_seeds,
                        use_liked_seeds=use_liked_seeds,
                    )
            _print_seed_result(result)

    _run(run())


@app.command("seed-llm")
def seed_llm(
    genre: str = typer.Option(
        ...,
        "--genre",
        "-g",
        help='Genre focus, for example "Melodic Techno & Afro House".',
    ),
    count: int = typer.Option(
        100,
        "--count",
        min=1,
        help="Number of curated artists to request from the LLM.",
    ),
) -> None:
    """Ask the configured local LLM for additional underground seed artists."""

    async def run() -> None:
        async with Container() as container:
            assert container.build_seed_list is not None
            assert container.catalog_write_lock is not None
            genres = tuple(part.strip() for part in genre.split(",") if part.strip())
            async with container.catalog_write_lock.acquire("seed_llm"):
                result = await container.build_seed_list.execute(
                    use_deezer=False,
                    llm_genres=genres,
                    llm_count=count,
                )
            _print_seed_result(result)

    _run(run())


@app.command("seed-itunes")
def seed_itunes(
    terms: str | None = typer.Option(
        None,
        "--terms",
        "-t",
        help="Comma-separated keywords/labels to crawl (omitted = built-in techno list).",
    ),
    tracks_per_term: int = typer.Option(
        200,
        "--tracks-per-term",
        min=1,
        max=200,
        help="Maximum tracks per keyword (iTunes limit 200).",
    ),
    expand_compilations: bool = typer.Option(
        True,
        "--expand-compilations/--no-expand-compilations",
        help="Expand multi-artist compilation albums into full tracklists.",
    ),
    save_tracks: bool = typer.Option(
        True,
        "--save-tracks/--no-save-tracks",
        help="Persist tracks immediately into track repository.",
    ),
    min_year: int | None = typer.Option(
        None,
        "--min-year",
        help="Only keep tracks released in or after this year.",
    ),
    electronic_only: bool = typer.Option(
        True,
        "--electronic-only/--all-genres",
        help="Only keep tracks matching electronic genre tokens.",
    ),
    strict_review_broad_electronic: bool = typer.Option(
        True,
        "--strict-review-broad-electronic/--no-strict-review-broad-electronic",
        help="Route broad Electronic/Dance tracks to Staging Review instead of auto-saving.",
    ),
    allowed_genres: str | None = typer.Option(
        None,
        "--allowed-genres",
        help="Comma-separated genre tokens to allow.",
    ),
) -> None:
    """Crawl underground techno terms, labels, and compilations on iTunes."""
    parsed_allowed_genres = (
        tuple(dict.fromkeys(p.strip() for p in allowed_genres.split(",") if p.strip()))
        if allowed_genres
        else None
    )

    async def run() -> None:
        async with Container() as container:
            assert container.crawl_itunes_seeds is not None
            parsed_terms: tuple[str, ...] | None = None
            if terms is not None:
                parts = tuple(p.strip() for p in terms.split(",") if p.strip())
                if not parts:
                    console.print("[red]Error:[/] --terms must not be empty")
                    raise typer.Exit(1)
                parsed_terms = parts
            effective_terms = (
                parsed_terms if parsed_terms is not None else DEFAULT_TECHNO_TERMS
            )
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                console=console,
            ) as progress:
                task = progress.add_task(
                    "Crawling iTunes keywords", total=len(effective_terms)
                )

                def on_progress(
                    term: str, index: int, total: int, tracks_found: int
                ) -> None:
                    progress.update(
                        task,
                        total=total,
                        completed=index,
                        description=f"[cyan]{term}[/] ({tracks_found} tracks)",
                    )

                assert container.catalog_write_lock is not None
                async with container.catalog_write_lock.acquire("seed_itunes"):
                    result = await container.crawl_itunes_seeds.execute(
                        terms=parsed_terms,
                        tracks_per_term=tracks_per_term,
                        expand_compilations=expand_compilations,
                        save_tracks=save_tracks,
                        min_year=min_year,
                        electronic_only=electronic_only,
                        allowed_genres=parsed_allowed_genres,
                        strict_review_broad_electronic=strict_review_broad_electronic,
                        progress=on_progress,
                    )

            table = Table(title="iTunes keyword crawl")
            table.add_column("Metric")
            table.add_column("Value", justify="right")
            table.add_row("Terms processed", str(result.terms_processed))
            table.add_row("Terms failed", str(result.terms_failed))
            table.add_row("Tracks found", str(result.tracks_found))
            table.add_row("Tracks saved", str(result.tracks_saved))
            table.add_row("Tracks staged", str(getattr(result, "tracks_staged", 0)))
            table.add_row("Artists discovered", str(result.artists_discovered))
            if getattr(result, "rate_limited", False):
                table.add_row("Rate limited", "Yes (remaining terms skipped)")
            console.print(table)

    _run(run())


@app.command("fetch-metadata")
def fetch_metadata(
    artists_limit: int = typer.Option(
        50,
        "--artists-limit",
        min=1,
        help="Maximum pending/failed seeds to fetch in this run.",
    ),
    tracks_per_artist: int = typer.Option(
        200,
        "--tracks-per-artist",
        min=1,
        help="Maximum tracks to keep per artist (iTunes returns up to 200).",
    ),
    retry_failed: bool = typer.Option(
        False,
        "--retry-failed",
        help="Retry seeds marked failed by an earlier run.",
    ),
    retry_filtered: bool = typer.Option(
        False,
        "--retry-filtered",
        help="Retry seeds marked review_only or filtered_empty.",
    ),
    include_untrusted: bool = typer.Option(
        False,
        "--include-untrusted",
        help="Include untrusted snowball pending seeds.",
    ),
    auto_index: bool = typer.Option(
        False,
        "--auto-index",
        help="Automatically index audio previews for newly fetched tracks.",
    ),
    min_year: int | None = typer.Option(
        None,
        "--min-year",
        help="Only keep tracks released in or after this year.",
    ),
    electronic_only: bool = typer.Option(
        True,
        "--electronic-only/--all-genres",
        help="Only keep tracks matching electronic genre tokens.",
    ),
    strict_review_broad_electronic: bool = typer.Option(
        True,
        "--strict-review-broad-electronic/--no-strict-review-broad-electronic",
        help="Route broad Electronic/Dance tracks to Staging Review instead of auto-saving.",
    ),
    allowed_genres: str | None = typer.Option(
        None,
        "--allowed-genres",
        help="Comma-separated genre tokens to allow.",
    ),
) -> None:
    """Fetch iTunes metadata for the highest-priority pending seeds."""
    parsed_allowed_genres = (
        tuple(dict.fromkeys(p.strip() for p in allowed_genres.split(",") if p.strip()))
        if allowed_genres
        else None
    )

    async def run() -> None:
        async with Container() as container:
            assert container.fetch_catalog_metadata is not None
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                console=console,
            ) as progress:
                task = progress.add_task("Fetching iTunes metadata", total=None)

                def on_progress(seed: Any, index: int, total: int) -> None:
                    progress.update(
                        task,
                        total=total,
                        completed=index - 1,
                        description=f"[cyan]{seed.name}[/]",
                    )

                assert container.catalog_write_lock is not None
                async with container.catalog_write_lock.acquire("fetch_metadata"):
                    result = await container.fetch_catalog_metadata.execute(
                        artists_limit=artists_limit,
                        tracks_per_artist=tracks_per_artist,
                        retry_failed=retry_failed,
                        retry_filtered=retry_filtered,
                        trusted_seeds_only=not include_untrusted,
                        auto_index=auto_index,
                        min_year=min_year,
                        electronic_only=electronic_only,
                        allowed_genres=parsed_allowed_genres,
                        strict_review_broad_electronic=strict_review_broad_electronic,
                        progress=on_progress,
                    )
                progress.update(task, completed=result.artists_processed)

            table = Table(title="Metadata fetch")
            table.add_column("Metric")
            table.add_column("Value", justify="right")
            table.add_row("Artists processed", str(result.artists_processed))
            table.add_row("Artists failed", str(result.artists_failed))
            table.add_row("Artists skipped", str(getattr(result, "artists_skipped", 0)))
            table.add_row("Tracks found", str(result.tracks_found))
            table.add_row("Tracks saved", str(result.tracks_saved))
            table.add_row("Tracks staged", str(getattr(result, "tracks_staged", 0)))
            tracks_indexed = int(getattr(result, "tracks_indexed", 0))
            if auto_index or tracks_indexed > 0:
                table.add_row("Tracks indexed", str(tracks_indexed))
            if result.rate_limited:
                table.add_row("Rate limited", "Yes (remaining seeds left pending)")
            console.print(table)

    _run(run())


@app.command("fetch-artist")
def fetch_artist(
    artist: str = typer.Argument(
        ...,
        help="Artist name to fetch from iTunes.",
    ),
    tracks: int = typer.Option(
        50,
        "--tracks",
        "-t",
        min=1,
        max=200,
        help="Maximum tracks to fetch for this artist (up to 200).",
    ),
    auto_index: bool = typer.Option(
        True,
        "--auto-index/--no-auto-index",
        help="Automatically embed audio previews for newly fetched tracks.",
    ),
    discover_related: bool = typer.Option(
        False,
        "--discover-related/--no-discover-related",
        help="Discover related artists via Deezer and add as pending seeds.",
    ),
    related_limit: int = typer.Option(
        10,
        "--related-limit",
        min=1,
        max=50,
        help="Maximum related artists to discover when --discover-related is enabled.",
    ),
    min_year: int | None = typer.Option(
        None,
        "--min-year",
        help="Only keep tracks released in or after this year.",
    ),
    electronic_only: bool = typer.Option(
        True,
        "--electronic-only/--all-genres",
        help="Only keep tracks matching electronic genre tokens.",
    ),
) -> None:
    """Fetch tracks for a specific artist, auto-index audio, and optionally discover related seeds."""

    async def run() -> None:
        async with Container() as container:
            assert container.fetch_artist_tracks is not None
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                TimeElapsedColumn(),
                console=console,
            ) as progress:
                task = progress.add_task(f"Fetching '{artist}'", total=None)

                def on_progress(p: Any) -> None:
                    progress.update(
                        task,
                        total=p.total or None,
                        completed=p.processed,
                        description=f"[cyan]{p.stage}[/] - {p.message}",
                    )

                assert container.catalog_write_lock is not None
                async with container.catalog_write_lock.acquire("fetch_artist"):
                    result = await container.fetch_artist_tracks.execute(
                        artist,
                        tracks_limit=tracks,
                        auto_index=auto_index,
                        discover_related=discover_related,
                        related_limit=related_limit,
                        min_year=min_year,
                        electronic_only=electronic_only,
                        progress=on_progress,
                    )
                progress.update(task, completed=result.tracks_saved)

            table = Table(title=f"Fetch Artist: {result.artist}")
            table.add_column("Metric")
            table.add_column("Value", justify="right")
            table.add_row("Artist", result.artist)
            table.add_row("Tracks found", str(result.tracks_found))
            table.add_row("Tracks saved", str(result.tracks_saved))
            table.add_row("Tracks indexed", str(result.tracks_indexed))
            table.add_row("Related seeds discovered", str(result.related_seeds_found))
            console.print(table)

    _run(run())


