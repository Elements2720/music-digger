"""Shared Typer apps, Rich console, and synchronous runner helpers for CLI modules."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

import typer
from rich.console import Console
from rich.table import Table

T = TypeVar("T")

app = typer.Typer(
    name="dig",
    help="DigDeeper Local: local DJ catalog and seed management.",
    no_args_is_help=True,
)
pilot_app = typer.Typer(
    name="pilot",
    help="Opt-in Colab indexing pilot (explicit disposable paths only; refuses live storage).",
    no_args_is_help=True,
)
app.add_typer(pilot_app, name="pilot")
console = Console()


def _format_memory(probe: Any) -> str:
    """One-line RAM/VRAM readout from the wired hardware probe."""
    try:
        info = probe.probe()
        parts: list[str] = []
        if info.ram_total_mb is not None:
            used = info.ram_total_mb - (info.ram_free_mb or 0)
            parts.append(f"RAM {used / 1024:.1f}/{info.ram_total_mb / 1024:.1f} GB")
        if info.vram_total_mb is not None and info.vram_free_mb is not None:
            used = info.vram_total_mb - info.vram_free_mb
            parts.append(f"VRAM {used / 1024:.1f}/{info.vram_total_mb / 1024:.1f} GB")
        return f"[dim]{' | '.join(parts)}[/]" if parts else ""
    except Exception:  # memory display must never break indexing
        return ""


def _print_seed_result(result: Any) -> None:
    table = Table(title="Seed list")
    table.add_column("Metric")
    table.add_column("Value", justify="right")
    table.add_row("Discovered", str(result.discovered))
    table.add_row("LLM generated", str(result.llm_generated))
    table.add_row("Rows written", str(result.written))
    table.add_row("New pending", str(getattr(result, "new_pending", 0)))
    table.add_row("Already known", str(getattr(result, "already_known", 0)))
    table.add_row("Electronic total", str(result.electronic_total))
    table.add_row("General total", str(result.general_total))
    console.print(table)


def _run(coroutine: Coroutine[Any, Any, T]) -> T:
    try:
        return asyncio.run(coroutine)
    except KeyboardInterrupt:
        console.print("[yellow]Interrupted[/]")
        raise typer.Exit(130) from None
    except Exception as exc:
        console.print(f"[red]Error:[/] {exc}")
        raise typer.Exit(1) from exc

