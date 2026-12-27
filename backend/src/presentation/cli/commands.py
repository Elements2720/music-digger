"""Typer + Rich command line entry point: root commands and module wiring."""

from __future__ import annotations

import asyncio

import typer
from rich.table import Table

from container import Container

from . import curation_commands as _curation_commands  # noqa: F401
from . import pilot_commands as _pilot_commands  # noqa: F401
from . import pipeline_commands as _pipeline_commands  # noqa: F401
from .shared import _run, app, console


def main() -> None:
    """Console-script entry point."""
    app()


@app.command("check-hw")
def check_hw() -> None:
    """Verify ffmpeg, PyTorch, CUDA, GPU, VRAM, and RAM on this machine."""

    async def run() -> None:
        async with Container() as container:
            assert container.hardware_probe is not None
            info = await asyncio.to_thread(container.hardware_probe.probe)

        table = Table(title="Hardware check")
        table.add_column("Component")
        table.add_column("Value")
        table.add_row(
            "ffmpeg",
            (
                f"[green]{info.ffmpeg_path}[/]\n[dim]{info.ffmpeg_version}[/]"
                if info.has_ffmpeg
                else "[red]not found - install FFmpeg and add it to PATH[/]"
            ),
        )
        table.add_row(
            "PyTorch",
            info.torch_version or "[red]not installed[/]",
        )
        if info.cuda_available:
            assert info.gpu_name is not None
            table.add_row(
                "CUDA",
                f"[green]available[/] (CUDA {info.cuda_version or '?'})",
            )
            table.add_row("GPU", info.gpu_name)
            table.add_row("VRAM (free/total)", info.vram_summary())
        else:
            table.add_row(
                "CUDA",
                "[yellow]unavailable - OpenMuQ / Discogs-MAEST will run on CPU[/]",
            )
            table.add_row("GPU", "[dim]none detected[/]")
        table.add_row("RAM (free/total)", info.ram_summary())
        console.print(table)

        if not info.has_ffmpeg or info.torch_version is None:
            console.print(
                "[yellow]Warning:[/] audio indexing needs both ffmpeg and "
                "PyTorch installed."
            )

    _run(run())


@app.command("stats")
def stats() -> None:
    """Print seed, track, and catalog analytics."""

    async def run() -> None:
        async with Container() as container:
            assert container.seed_repository is not None
            assert container.track_repository is not None
            seed_counts = await container.seed_repository.get_dashboard_counts()
            analytics = await container.track_repository.get_catalog_analytics()

            table = Table(title="DigDeeper Local stats")
            table.add_column("Metric")
            table.add_column("Value", justify="right")
            table.add_row("Seeds total", str(seed_counts["total"]))
            table.add_row("Seeds pending", str(seed_counts["pending"]))
            table.add_row(
                "Seeds trusted pending", str(seed_counts.get("trusted_pending", 0))
            )
            table.add_row(
                "Seeds snowball/untrusted pending",
                str(seed_counts.get("untrusted_pending", 0)),
            )
            table.add_row("Seeds fetched", str(seed_counts["fetched"]))
            table.add_row("Seeds failed", str(seed_counts["failed"]))
            if seed_counts.get("review_only", 0) > 0:
                table.add_row("Seeds review_only", str(seed_counts["review_only"]))
            if seed_counts.get("filtered_empty", 0) > 0:
                table.add_row(
                    "Seeds filtered_empty", str(seed_counts["filtered_empty"])
                )
            table.add_row("Seeds electronic", str(seed_counts["electronic"]))
            table.add_row("Seeds general", str(seed_counts["general"]))
            table.add_row("Tracks total", str(analytics.total_tracks))
            table.add_row("Tracks embedded", str(analytics.total_embedded))
            table.add_row("Total artists", str(analytics.total_artists))
            table.add_row("Local tracks", str(analytics.total_local))
            table.add_row("iTunes tracks", str(analytics.total_itunes))
            console.print(table)

            if analytics.genres:
                genre_table = Table(title="Top Genres")
                genre_table.add_column("Genre")
                genre_table.add_column("Tracks", justify="right")
                genre_table.add_column("Embedded", justify="right")
                for g in analytics.genres[:8]:
                    genre_table.add_row(
                        g.genre, str(g.track_count), str(g.embedded_count)
                    )
                console.print(genre_table)

    _run(run())


@app.command("serve")
def serve(
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Bind address (localhost by default; there is no authentication).",
    ),
    port: int = typer.Option(
        8000,
        "--port",
        min=1,
        max=65535,
        help="HTTP port for the web UI.",
    ),
) -> None:
    """Launch the local Mission Control web UI (FastAPI + SSE)."""

    # Imported lazily: the CLI stays fast for users who never open the UI.
    from presentation.api import create_app
    from presentation.api.host_origin_policy import resolve_local_api_policy
    from presentation.api.server import create_uvicorn_server

    policy = resolve_local_api_policy(serve_port=port)
    console.print(
        f"[green]DigDeeper Local[/] -> [bold]http://{host}:{port}[/] (Ctrl+C to stop)"
    )
    create_uvicorn_server(
        create_app(policy=policy),
        host=host,
        port=port,
        log_level="info",
        shutdown_deadline=5.0,
    ).run()


if __name__ == "__main__":
    main()
