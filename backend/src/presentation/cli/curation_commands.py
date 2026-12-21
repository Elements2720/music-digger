"""CLI commands for digging, DJ set analysis, curation, cleanup, and downloads."""

from __future__ import annotations

import sqlite3
from contextlib import nullcontext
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

from container import Container
from domain.entities.search import SearchFilter
from domain.entities.track import SeedArtist
from domain.normalization import normalize_artist_key
from domain.use_cases import (
    SetNotEmbeddedError,
    SetNotFoundError,
    TrackNotEmbeddedError,
    TrackNotFoundError,
)

from .shared import _run, app, console


@app.command("dig")
def dig(
    track_id: str = typer.Argument(..., help="Track id to dig from."),
    limit: int = typer.Option(10, "--limit", min=1, help="Matches to show."),
    bpm_tolerance: float | None = typer.Option(
        None,
        "--bpm-tolerance",
        help="Restrict matches to reference BPM +- tolerance.",
    ),
    harmonic: bool = typer.Option(
        False,
        "--harmonic",
        help="Restrict matches to harmonically compatible Camelot keys.",
    ),
    genre: str | None = typer.Option(
        None,
        "--genre",
        help="Exact genre filter (case-insensitive).",
    ),
    min_year: int | None = typer.Option(
        None,
        "--min-year",
        help="Restrict matches to tracks released in or after this year.",
    ),
    max_year: int | None = typer.Option(
        None,
        "--max-year",
        help="Restrict matches to tracks released in or before this year.",
    ),
    exclude_heard: bool = typer.Option(
        False, "--exclude-heard", help="Skip tracks already marked heard."
    ),
) -> None:
    """Find the closest sounding tracks to a catalog track."""

    async def run() -> None:
        async with Container() as container:
            assert container.dig_similar_tracks is not None
            search_filter = SearchFilter(
                limit=limit,
                genre_filter=genre,
                min_year=min_year,
                max_year=max_year,
                exclude_heard=exclude_heard,
            )
            try:
                result = await container.dig_similar_tracks.execute(
                    track_id,
                    search_filter,
                    bpm_tolerance=bpm_tolerance,
                    harmonic=harmonic,
                )
            except (TrackNotFoundError, TrackNotEmbeddedError) as exc:
                console.print(f"[red]Error:[/] {exc}")
                raise typer.Exit(1) from exc

        reference = result.reference
        console.print(
            f"[bold]Digging from:[/] {reference.display_name}"
            + (f" [dim]({reference.bpm}, {reference.key})[/]" if reference.bpm else "")
        )
        if not result.matches:
            console.print("[yellow]No matching tracks found.[/]")
            return
        table = Table(title=f"Top {len(result.matches)} matches")
        table.add_column("Title")
        table.add_column("Artist")
        table.add_column("Match %", justify="right")
        table.add_column("BPM", justify="right")
        table.add_column("Key", justify="center")
        table.add_column("Genre")
        for match in result.matches:
            track = match.track
            table.add_row(
                track.title,
                track.artist,
                f"{match.similarity_percent:.1f}",
                f"{track.bpm.value:g}" if track.bpm else "-",
                track.key.notation if track.key else "-",
                track.genre or "-",
            )
        console.print(table)

    _run(run())


@app.command("list-tracks")
def list_tracks(
    limit: int = typer.Option(20, "--limit", min=1, help="Rows to show."),
    offset: int = typer.Option(0, "--offset", min=0, help="Rows to skip."),
) -> None:
    """List embedded tracks (id, BPM, key) so you can pick one to dig from."""

    async def run() -> None:
        async with Container() as container:
            assert container.track_repository is not None
            tracks = await container.track_repository.list_embedded(
                limit=limit, offset=offset
            )
            embedded_total = await container.track_repository.count_embedded()

        if not tracks:
            console.print("[yellow]No embedded tracks yet.[/] Run `dig index` first.")
            return
        table = Table(title=f"Embedded tracks ({embedded_total} total)")
        table.add_column("ID", style="dim")
        table.add_column("Artist")
        table.add_column("Title")
        table.add_column("BPM", justify="right")
        table.add_column("Key", justify="center")
        for track in tracks:
            table.add_row(
                track.id,
                track.artist,
                track.title,
                f"{track.bpm.value:g}" if track.bpm else "-",
                track.key.notation if track.key else "-",
            )
        console.print(table)

    _run(run())


@app.command("analyze-set")
def analyze_set(
    source: str = typer.Argument(
        ...,
        help="DJ set URL (YouTube/SoundCloud/Mixcloud/...) or local audio file path.",
    ),
    shazam: bool = typer.Option(
        True,
        "--shazam/--no-shazam",
        help="Identify unidentified passages via Shazam fingerprinting.",
    ),
    comments: bool = typer.Option(
        True,
        "--comments/--no-comments",
        help="Extract a tracklist from post comments via the local LLM.",
    ),
    keep_audio: bool = typer.Option(
        False,
        "--keep-audio",
        help="Keep the downloaded audio in the storage cache after analysis.",
    ),
    shazam_probes: int = typer.Option(
        3,
        "--shazam-probes",
        min=1,
        max=5,
        help="Number of Shazam probe positions per passage (default 3: 50%, 30%, 70% with early exit).",
    ),
    cookies: Path | None = typer.Option(
        None,
        "--cookies",
        help="Netscape cookies.txt for this run (one-off override for "
        "YTDLP_COOKIES_FILE; wins over --cookies-from-browser).",
    ),
    cookies_from_browser: str | None = typer.Option(
        None,
        "--cookies-from-browser",
        help="Browser profile to read cookies from for this run (one-off "
        "override for YTDLP_COOKIES_FROM_BROWSER): firefox, edge, chrome, "
        "brave, chromium, ...",
    ),
) -> None:
    """Download (or locate) a DJ set, split it into passages, and identify them."""

    async def run() -> None:
        async with Container() as container:
            assert container.analyze_dj_set is not None
            assert container.set_downloader is not None
            container.set_downloader.apply_cookie_overrides(
                cookies_file=cookies,
                cookies_from_browser=cookies_from_browser,
            )
            with Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                MofNCompleteColumn(),
                TextColumn("{task.fields[detail]}"),
                TimeElapsedColumn(),
                console=console,
            ) as progress:
                task = progress.add_task("Analyzing set", total=None, detail="")

                def on_progress(event: Any) -> None:
                    progress.update(
                        task,
                        total=event.total or None,
                        completed=event.completed,
                        description=f"[cyan]{event.stage}[/]",
                        detail=event.message,
                    )

                lock_ctx = (
                    container.catalog_write_lock.acquire("analyze_set")
                    if container.catalog_write_lock is not None
                    else nullcontext()
                )
                async with lock_ctx:
                    dj_set = await container.analyze_dj_set.execute(
                        source,
                        destination_dir=container.settings.set_cache_dir,
                        use_shazam=shazam,
                        use_comments=comments,
                        keep_audio=keep_audio,
                        shazam_probes=shazam_probes,
                        progress=on_progress,
                    )

        identified = sum(1 for p in dj_set.passages if p.exact_id_match)
        table = Table(title="Set analyzed")
        table.add_column("Metric")
        table.add_column("Value", justify="right")
        table.add_row("Set ID", dj_set.id)
        table.add_row("Title", dj_set.title)
        if dj_set.artist:
            table.add_row("Artist", dj_set.artist)
        table.add_row("Passages", str(len(dj_set.passages)))
        table.add_row("Identified", str(identified))
        if dj_set.bpm_min is not None and dj_set.bpm_max is not None:
            table.add_row(
                "BPM range",
                f"{dj_set.bpm_min.value:g} - {dj_set.bpm_max.value:g}",
            )
        console.print(table)
        console.print(
            f"Dig into it with: [bold]dig show-set {dj_set.id} --tab tracks[/]"
        )

    _run(run())


@app.command("show-set")
def show_set(
    set_id: str = typer.Argument(..., help="DJ set id (see `dig list-sets`)."),
    tab: str = typer.Option(
        "tracklist",
        "--tab",
        help="Which view to show: tracklist (IDs), tracks (dig), or sets.",
    ),
    limit: int = typer.Option(30, "--limit", min=1, help="Rows to show."),
    bpm_tolerance: float | None = typer.Option(
        None,
        "--bpm-tolerance",
        help="Restrict the tracks view to passage BPM +/- tolerance.",
    ),
    exclude_heard: bool = typer.Option(
        False, "--exclude-heard", help="Skip tracks already marked heard."
    ),
    genre: str | None = typer.Option(
        None,
        "--genre",
        help="Exact genre filter (case-insensitive) for the tracks view.",
    ),
) -> None:
    """Show a stored DJ set: its IDs, its closest tracks, or similar sets."""

    async def run() -> None:
        async with Container() as container:
            assert container.set_repository is not None
            assert container.find_similar_for_set is not None
            try:
                found = await container.set_repository.get_by_id(set_id)
                if found is None:
                    raise SetNotFoundError(f"DJ set {set_id!r} is not stored locally")
                if tab == "tracklist":
                    _print_set_tracklist(found)
                elif tab == "tracks":
                    search_filter = SearchFilter(
                        limit=min(limit, 500),
                        genre_filter=genre,
                        exclude_heard=exclude_heard,
                    )
                    dig_result = await container.find_similar_for_set.similar_tracks(
                        set_id,
                        search_filter,
                        limit=limit,
                        bpm_tolerance=bpm_tolerance,
                    )
                    _print_set_dig(found, dig_result.matches)
                elif tab == "sets":
                    matches = await container.find_similar_for_set.similar_sets(
                        set_id, limit=limit
                    )
                    _print_similar_sets(found, matches)
                else:
                    console.print(
                        f"[red]Error:[/] unknown --tab {tab!r} "
                        "(use tracklist, tracks, or sets)"
                    )
                    raise typer.Exit(1)
            except (SetNotFoundError, SetNotEmbeddedError) as exc:
                console.print(f"[red]Error:[/] {exc}")
                raise typer.Exit(1) from exc

    _run(run())


@app.command("list-sets")
def list_sets(
    limit: int = typer.Option(20, "--limit", min=1, help="Rows to show."),
) -> None:
    """List analyzed DJ sets so you can pick one to show or dig from."""

    async def run() -> None:
        async with Container() as container:
            assert container.set_repository is not None
            sets = await container.set_repository.list_all(limit=limit)
            total = await container.set_repository.count()

        if not sets:
            console.print(
                "[yellow]No analyzed sets yet.[/] Run `dig analyze-set` first."
            )
            return
        table = Table(title=f"Analyzed sets ({total} total)")
        table.add_column("ID", style="dim")
        table.add_column("Artist")
        table.add_column("Title")
        table.add_column("Passages", justify="right")
        table.add_column("IDs", justify="right")
        table.add_column("BPM", justify="right")
        for dj_set in sets:
            identified = sum(1 for p in dj_set.passages if p.exact_id_match)
            bpm = (
                f"{dj_set.bpm_min.value:g}-{dj_set.bpm_max.value:g}"
                if dj_set.bpm_min is not None and dj_set.bpm_max is not None
                else "-"
            )
            table.add_row(
                dj_set.id,
                dj_set.artist or "-",
                dj_set.title,
                str(len(dj_set.passages)),
                str(identified),
                bpm,
            )
        console.print(table)

    _run(run())


@app.command("mark-heard")
def mark_heard(
    track_id: str = typer.Argument(..., help="Track id to mark as heard."),
) -> None:
    """Mark a track as heard so `--exclude-heard` skips it in future digs."""

    async def run() -> None:
        async with Container() as container:
            assert container.track_repository is not None
            assert container.catalog_write_lock is not None
            async with container.catalog_write_lock.acquire("mark_heard"):
                found = await container.track_repository.get_by_id(track_id)
                if found is None:
                    console.print(
                        f"[red]Error:[/] track {track_id!r} is not in the catalog"
                    )
                    raise typer.Exit(1)
                await container.track_repository.mark_heard(track_id)
        console.print(f"[green]Marked {found.display_name} as heard.[/]")

    _run(run())


def _print_set_tracklist(dj_set: Any) -> None:
    """The classic tracklist view: every identified passage in order."""
    console.print(
        f"[bold]{dj_set.title}[/]"
        + (f" [dim]by {dj_set.artist}[/]" if dj_set.artist else "")
        + f" [dim]({dj_set.id})[/]"
    )
    identified = [passage for passage in dj_set.passages if passage.exact_id_match]
    if not identified:
        console.print(
            "[yellow]No identified tracks.[/] "
            "Try `--tab tracks` for the closest matches found per passage."
        )
        return
    table = Table(title=f"Tracklist ({len(identified)} identified)")
    table.add_column("Start")
    table.add_column("Artist")
    table.add_column("Title")
    table.add_column("Via", justify="center")
    table.add_column("BPM", justify="right")
    for passage in identified:
        start_seconds = passage.time_range.start_seconds
        minutes, seconds = divmod(int(start_seconds), 60)
        hours, minutes = divmod(minutes, 60)
        clock = (
            f"{hours:d}:{minutes:02d}:{seconds:02d}"
            if hours
            else f"{minutes:02d}:{seconds:02d}"
        )
        table.add_row(
            clock,
            passage.exact_id_artist or "-",
            passage.exact_id_title or "-",
            passage.exact_id_source or "-",
            f"{passage.bpm.value:g}" if passage.bpm else "-",
        )
    console.print(table)


def _print_set_dig(dj_set: Any, matches: Any) -> None:
    console.print(f"[bold]Digging from set:[/] {dj_set.title} [dim]({dj_set.id})[/]")
    if not matches:
        console.print("[yellow]No matching tracks found.[/]")
        return
    table = Table(title=f"Top {len(matches)} matches across all passages")
    table.add_column("Title")
    table.add_column("Artist")
    table.add_column("Match %", justify="right")
    table.add_column("BPM", justify="right")
    table.add_column("Key", justify="center")
    table.add_column("Genre")
    for match in matches:
        track = match.track
        table.add_row(
            track.title,
            track.artist,
            f"{match.similarity_percent:.1f}",
            f"{track.bpm.value:g}" if track.bpm else "-",
            track.key.notation if track.key else "-",
            track.genre or "-",
        )
    console.print(table)


def _print_similar_sets(dj_set: Any, matches: Any) -> None:
    console.print(f"[bold]Sets like:[/] {dj_set.title} [dim]({dj_set.id})[/]")
    if not matches:
        console.print(
            "[yellow]No similar sets yet.[/] Analyze more sets with `dig analyze-set`."
        )
        return
    table = Table(title=f"Top {len(matches)} similar sets")
    table.add_column("ID", style="dim")
    table.add_column("Artist")
    table.add_column("Title")
    table.add_column("Match %", justify="right")
    for match in matches:
        table.add_row(
            match.dj_set.id,
            match.dj_set.artist or "-",
            match.dj_set.title,
            f"{match.similarity_percent:.1f}",
        )
    console.print(table)


@app.command("delete-track")
def delete_track(
    track_id: str = typer.Argument(..., help="Track id to delete from the catalog."),
    blacklist: bool = typer.Option(
        False,
        "--blacklist/--no-blacklist",
        help="Also add to blacklist to prevent re-import.",
    ),
    reason: str | None = typer.Option(
        None, "--reason", help="Optional blacklist reason."
    ),
) -> None:
    """Delete a track from the catalog, optionally blacklisting it.

    Never deletes user audio files on disk (only DB rows).
    """

    async def run() -> None:
        async with Container() as container:
            assert container.manage_catalog is not None
            assert container.catalog_write_lock is not None
            async with container.catalog_write_lock.acquire("delete_track"):
                res = await container.manage_catalog.delete_track(
                    track_id, blacklist=blacklist, reason=reason
                )
            if not res.deleted:
                console.print(
                    f"[yellow]Track {track_id!r} not found or already deleted.[/]"
                )
                return
            msg = f"[green]Deleted track {track_id}[/]"
            if res.blacklisted:
                msg += " [cyan](blacklisted)[/]"
            console.print(msg)

    _run(run())


@app.command("delete-artist")
def delete_artist(
    artist_name: str = typer.Argument(
        ..., help="Artist name to delete from the catalog."
    ),
    blacklist: bool = typer.Option(
        False,
        "--blacklist/--no-blacklist",
        help="Also add to blacklist to prevent re-crawling.",
    ),
    reason: str | None = typer.Option(
        None, "--reason", help="Optional blacklist reason."
    ),
) -> None:
    """Delete an artist, all their tracks, and their seeds from the catalog.

    Never deletes user audio files on disk (only DB rows).
    """

    async def run() -> None:
        async with Container() as container:
            assert container.manage_catalog is not None
            assert container.catalog_write_lock is not None
            async with container.catalog_write_lock.acquire("delete_artist"):
                res = await container.manage_catalog.delete_artist(
                    artist_name, blacklist=blacklist, reason=reason
                )
            msg = (
                f"[green]Deleted artist {artist_name!r}: "
                f"{res.tracks_deleted} tracks removed, seed removed: {res.seed_removed}[/]"
            )
            if res.blacklisted:
                msg += " [cyan](blacklisted)[/]"
            console.print(msg)

    _run(run())


@app.command("blacklist-list")
def blacklist_list(
    kind: str | None = typer.Option(
        None, "--kind", help="Filter by kind: 'artist' or 'track'."
    ),
    query: str | None = typer.Option(
        None, "--query", "-q", help="Filter by search query."
    ),
    limit: int = typer.Option(50, "--limit", min=1, help="Max entries to list."),
) -> None:
    """List blacklisted artists and tracks."""

    async def run() -> None:
        async with Container() as container:
            assert container.manage_catalog is not None
            entries = await container.manage_catalog.list_blacklist(
                kind=kind, query=query, limit=limit
            )
            total = await container.manage_catalog.count_blacklist(
                kind=kind, query=query
            )

        if not entries:
            console.print("[yellow]No blacklist entries found.[/]")
            return

        table = Table(title=f"Blacklist ({total} total)")
        table.add_column("ID", justify="right")
        table.add_column("Kind")
        table.add_column("Display Name")
        table.add_column("Key", style="dim")
        table.add_column("Reason")
        table.add_column("Created", style="dim")
        for e in entries:
            table.add_row(
                str(e.id or "-"),
                e.kind,
                e.display_name,
                e.normalized_key,
                e.reason or "-",
                e.created_at or "-",
            )
        console.print(table)

    _run(run())


@app.command("blacklist-remove")
def blacklist_remove(
    entry_id: int = typer.Argument(..., help="Blacklist entry ID to remove."),
) -> None:
    """Remove an artist or track from the blacklist by ID."""

    async def run() -> None:
        async with Container() as container:
            assert container.manage_catalog is not None
            assert container.catalog_write_lock is not None
            async with container.catalog_write_lock.acquire("blacklist_remove"):
                removed = await container.manage_catalog.remove_blacklist_entry(entry_id)
            if not removed:
                console.print(f"[red]Error:[/] Blacklist entry {entry_id} not found.")
                raise typer.Exit(1)
            console.print(f"[green]Removed blacklist entry {entry_id}.[/]")

    _run(run())


@app.command("like-artist")
def like_artist_cmd(
    name: str = typer.Argument(..., help="Artist name to like."),
) -> None:
    """Like an artist to steer recommendations and discovery."""

    async def run() -> None:
        async with Container() as container:
            clean = name.strip()
            if not clean:
                console.print("[red]Error:[/] Artist name must not be empty.")
                raise typer.Exit(1)
            if container.blacklist_repository:
                norm_key = normalize_artist_key(clean)
                if await container.blacklist_repository.is_artist_blocked(norm_key):
                    console.print(
                        f"[red]Cannot like '{clean}': artist is blacklisted. Unblock first.[/]"
                    )
                    raise typer.Exit(1)
            assert container.liked_artist_repository is not None
            assert container.catalog_write_lock is not None
            async with container.catalog_write_lock.acquire("like_artist"):
                liked = await container.liked_artist_repository.like(clean)
                if container.seed_repository:
                    await container.seed_repository.record_discovery(
                        [SeedArtist(clean, 1.0, "electronic", source="liked-artist")],
                        priority_increment=0.5,
                    )
            container.track_repository.invalidate_all_caches()
            console.print(f"[green]Liked artist:[/] {liked.artist_name}")

    _run(run())


@app.command("unlike-artist")
def unlike_artist_cmd(
    name: str = typer.Argument(..., help="Artist name to unlike."),
) -> None:
    """Remove an artist from your liked artists."""

    async def run() -> None:
        async with Container() as container:
            assert container.liked_artist_repository is not None
            assert container.catalog_write_lock is not None
            async with container.catalog_write_lock.acquire("unlike_artist"):
                deleted = await container.liked_artist_repository.unlike(name.strip())
            container.track_repository.invalidate_all_caches()
            if deleted:
                console.print(f"[green]Unliked artist:[/] {name.strip()}")
            else:
                console.print(f"[yellow]Artist '{name.strip()}' was not liked.[/]")

    _run(run())


@app.command("liked-artists")
def liked_artists_cmd() -> None:
    """List all liked artists."""

    async def run() -> None:
        async with Container() as container:
            assert container.liked_artist_repository is not None
            liked = await container.liked_artist_repository.list_all()
            if not liked:
                console.print(
                    "[dim]No liked artists yet. Use `dig like-artist <name>`.[/]"
                )
                return
            table = Table(title=f"Liked Artists ({len(liked)})")
            table.add_column("Artist")
            table.add_column("Normalized Key", style="dim")
            table.add_column("Liked At", style="dim")
            for item in liked:
                table.add_row(
                    item.artist_name,
                    item.normalized_key,
                    str(item.created_at or "-"),
                )
            console.print(table)

    _run(run())


@app.command("like-track")
def like_track_cmd(
    track_id: str = typer.Argument(..., help="Track ID to like."),
) -> None:
    """Like a specific catalog track (3.0x default taste weight)."""

    async def run() -> None:
        async with Container() as container:
            clean = track_id.strip()
            if not clean:
                console.print("[red]Error:[/] Track ID must not be empty.")
                raise typer.Exit(1)
            assert container.track_repository is not None
            assert container.liked_track_repository is not None
            found = await container.track_repository.get_many([clean])
            if not found:
                console.print(f"[red]Error:[/] Track '{clean}' not found.")
                raise typer.Exit(1)
            try:
                await container.liked_track_repository.like(clean)
            except sqlite3.IntegrityError:
                console.print(f"[red]Error:[/] Track '{clean}' not found.")
                raise typer.Exit(1) from None
            container.track_repository.invalidate_all_caches()
            console.print(f"[green]Liked track:[/] {found[0].display_name} ({clean})")

    _run(run())


@app.command("unlike-track")
def unlike_track_cmd(
    track_id: str = typer.Argument(..., help="Track ID to unlike."),
) -> None:
    """Remove a track from your liked tracks."""

    async def run() -> None:
        async with Container() as container:
            clean = track_id.strip()
            assert container.track_repository is not None
            assert container.liked_track_repository is not None
            deleted = await container.liked_track_repository.unlike(clean)
            container.track_repository.invalidate_all_caches()
            if deleted:
                console.print(f"[green]Unliked track:[/] {clean}")
            else:
                console.print(f"[yellow]Track '{clean}' was not liked.[/]")

    _run(run())


@app.command("liked-tracks")
def liked_tracks_cmd(
    limit: int = typer.Option(100, "--limit", min=1, help="Max tracks to show."),
) -> None:
    """List liked tracks, newest first."""

    async def run() -> None:
        async with Container() as container:
            assert container.track_repository is not None
            assert container.liked_track_repository is not None
            entries = await container.liked_track_repository.list_all(limit=limit)
            if not entries:
                console.print(
                    "[dim]No liked tracks yet. Use `dig like-track <track_id>`.[/]"
                )
                return
            ids = [entry.track_id for entry in entries]
            found = await container.track_repository.get_many(ids)
            by_id = {track.id: track for track in found}
            table = Table(title=f"Liked Tracks ({len(entries)})")
            table.add_column("Track ID", style="dim")
            table.add_column("Artist")
            table.add_column("Title")
            table.add_column("Embed Source", style="dim")
            table.add_column("Liked At", style="dim")
            for entry in entries:
                track = by_id.get(entry.track_id)
                table.add_row(
                    entry.track_id,
                    track.artist if track is not None else "-",
                    track.title if track is not None else "-",
                    str(track.embed_source or "-") if track is not None else "-",
                    str(entry.created_at or "-"),
                )
            console.print(table)

    _run(run())


@app.command("seeds-list")
def seeds_list(
    status: str | None = typer.Option(
        None,
        "--status",
        help="Filter by status (pending, fetched, failed).",
    ),
    source: str | None = typer.Option(
        None,
        "--source",
        help="Filter by seed source.",
    ),
    category: str | None = typer.Option(
        None,
        "--category",
        help="Filter by category (electronic, general).",
    ),
    query: str | None = typer.Option(
        None,
        "--query",
        "-q",
        help="Search seed artist name.",
    ),
    limit: int = typer.Option(50, "--limit", min=1, help="Rows to show."),
    offset: int = typer.Option(0, "--offset", min=0, help="Rows to skip."),
) -> None:
    """List pending/fetched/failed seeds in the discovery queue."""

    async def run() -> None:
        async with Container() as container:
            assert container.seed_repository is not None
            seeds, total = await container.seed_repository.list_seeds(
                status=status,
                source=source,
                category=category,
                query=query,
                limit=limit,
                offset=offset,
            )
            breakdown = await container.seed_repository.get_breakdown()

        if not seeds:
            console.print("[yellow]No seeds matching criteria.[/]")
            return

        console.print(
            f"Total seeds: {breakdown.total} "
            f"(pending: {breakdown.pending}, fetched: {breakdown.fetched}, failed: {breakdown.failed})"
        )
        table = Table(title=f"Seeds ({total} matching)")
        table.add_column("Artist")
        table.add_column("Category")
        table.add_column("Source")
        table.add_column("Priority", justify="right")
        table.add_column("Status", justify="center")
        for s in seeds:
            table.add_row(
                s.name,
                s.category,
                s.source,
                f"{s.priority_score:.2f}",
                s.status,
            )
        console.print(table)

    _run(run())


@app.command("seeds-purge")
def seeds_purge(
    status: str | None = typer.Option(
        None,
        "--status",
        help="Purge seeds matching status (pending, fetched, failed).",
    ),
    source: str | None = typer.Option(
        None,
        "--source",
        help="Purge seeds matching source.",
    ),
    category: str | None = typer.Option(
        None,
        "--category",
        help="Purge seeds matching category.",
    ),
    malformed: bool = typer.Option(
        False,
        "--malformed",
        help="Purge only malformed bracketed seed names.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview malformed seeds without deleting rows (requires --malformed).",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Skip confirmation prompt.",
    ),
) -> None:
    """Purge seeds matching criteria from the database."""
    if malformed and (source is not None or category is not None):
        console.print(
            "[red]Error:[/] --malformed cannot be combined with --source or --category."
        )
        raise typer.Exit(1)
    if dry_run and not malformed:
        console.print(
            "[red]Error:[/] --dry-run is only supported together with --malformed."
        )
        raise typer.Exit(1)

    async def run() -> None:
        async with Container() as container:
            assert container.seed_repository is not None
            if not force and not dry_run:
                prompt_msg = (
                    f"Purge seeds (status={status}, source={source}, "
                    f"category={category}, malformed={malformed})?"
                )
                if not typer.confirm(prompt_msg):
                    raise typer.Abort()
            try:
                if malformed:
                    if dry_run:
                        report = await container.seed_repository.purge_malformed_seeds_report(
                            status=status or "pending",
                            dry_run=True,
                        )
                        console.print(
                            f"[yellow]Dry-run:[/] scanned {report.scanned} seed(s), "
                            f"{report.removed_seeds} malformed match(es)."
                        )
                        if report.sample_names:
                            console.print(
                                f"[dim]Sample:[/] {', '.join(report.sample_names)}"
                            )
                        return
                    assert container.catalog_write_lock is not None
                    async with container.catalog_write_lock.acquire("purge_seeds"):
                        report = await container.seed_repository.purge_malformed_seeds_report(
                            status=status or "pending",
                            dry_run=False,
                        )
                    purged = int(report.purged or 0)
                else:
                    assert container.catalog_write_lock is not None
                    async with container.catalog_write_lock.acquire("purge_seeds"):
                        purged = await container.seed_repository.purge_seeds(
                            status=status or "pending",
                            source=source,
                            category=category,
                        )
            except ValueError as exc:
                console.print(f"[red]Error:[/] {exc}")
                raise typer.Exit(1) from exc
            console.print(f"[green]Purged {purged} seed(s).[/]")

    _run(run())


@app.command("download")
def download(
    track_id: str = typer.Argument(..., help="Track ID to download."),
    force: bool = typer.Option(
        False,
        "--force",
        "-f",
        help="Re-download even if already downloaded.",
    ),
) -> None:
    """Download full-length audio for a catalog track via AMDL."""

    async def run() -> None:
        async with Container() as container:
            track = await container.track_repository.get_metadata_by_id(track_id)
            if track is None:
                console.print(f"[red]Track not found:[/] {track_id}")
                raise typer.Exit(1)

            console.print(
                f"[cyan]Downloading:[/] {track.artist} - {track.title} ({track.id})"
            )
            assert container.catalog_write_lock is not None
            async with container.catalog_write_lock.acquire("download_track"):
                result = await container.download_tracks.download_one(
                    track_id,
                    force=force,
                )
            console.print(f"[green]Saved ({result.format}):[/] {result.file_path}")

    _run(run())


@app.command("cleanup-preview")
def cleanup_preview(
    genre: str | None = typer.Option(None, "--genre", help="Filter by genre."),
    source: str | None = typer.Option(None, "--source", help="Filter by source."),
    max_taste_percent: float | None = typer.Option(None, "--max-taste", help="Max taste percent."),
    min_year: int | None = typer.Option(None, "--min-year", help="Minimum release year."),
    max_year: int | None = typer.Option(None, "--max-year", help="Maximum release year."),
    include_unknown_year: bool = typer.Option(False, "--include-unknown-year", help="Include artists with unknown release years."),
    include_unindexed: bool = typer.Option(False, "--include-unindexed", help="Include zero-indexed artists when taste cutoff is set."),
    blacklist: bool = typer.Option(True, "--blacklist/--no-blacklist", help="Blacklist deleted artists."),
    reason: str | None = typer.Option(None, "--reason", help="Optional reason for blacklisting."),
) -> None:
    """Create a persisted exact-track cleanup preview and print its preview ID and digest."""
    from domain.use_cases.manage_catalog import BulkCleanupCriteria

    async def _exec() -> None:
        async with Container() as container:
            criteria = BulkCleanupCriteria(
                genre=genre,
                source=source,
                max_taste_percent=max_taste_percent,
                min_year=min_year,
                max_year=max_year,
                include_unknown_year=include_unknown_year,
                include_unindexed=include_unindexed,
                blacklist=blacklist,
                reason=reason,
            )
            preview = await container.manage_catalog.prepare_cleanup_preview(criteria)
            console.print(
                f"[cyan]Preview ID:[/] {preview.preview_id}\n"
                f"[cyan]Digest:[/]     {preview.preview_digest}\n"
                f"[cyan]Artists:[/]    {preview.artist_count}\n"
                f"[cyan]Tracks:[/]     {preview.track_count}"
            )

    _run(_exec())


@app.command("cleanup-confirm")
def cleanup_confirm(
    preview_id: str = typer.Argument(..., help="Persisted cleanup preview ID."),
    preview_digest: str = typer.Argument(..., help="SHA-256 preview digest."),
    blacklist: bool | None = typer.Option(None, "--blacklist/--no-blacklist", help="Override blacklist flag."),
) -> None:
    """Execute a persisted preview-bound cleanup run."""

    async def _exec() -> None:
        async with Container() as container:
            res = await container.manage_catalog.execute_cleanup_run(
                preview_id,
                expected_preview_digest=preview_digest,
                blacklist_override=blacklist,
            )
            console.print(
                f"[green]Completed {res.run_id}[/]: tracks_deleted={res.tracks_deleted}, "
                f"artists_deleted={res.artists_deleted}, seeds_removed={res.seeds_removed}, "
                f"blacklisted={res.blacklisted_count}, blocks_withheld={res.blocks_withheld}"
            )

    _run(_exec())


@app.command("cleanup-retry")
def cleanup_retry(
    run_id: str = typer.Argument(..., help="Interrupted or failed cleanup run ID."),
) -> None:
    """Resume an interrupted or failed exact-track cleanup run."""

    async def _exec() -> None:
        async with Container() as container:
            assert container.manage_catalog is not None
            res = await container.manage_catalog.retry_cleanup_run(run_id)
            console.print(
                f"[green]Resumed {run_id}[/]: tracks_deleted={res.tracks_deleted}, "
                f"artists_deleted={res.artists_deleted}, seeds_removed={res.seeds_removed}, "
                f"blacklisted={res.blacklisted_count}, blocks_withheld={res.blocks_withheld}"
            )

    _run(_exec())


