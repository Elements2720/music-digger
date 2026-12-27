"""Mapping between ``Track``, the ``tracks`` table, and LanceDB rows."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from domain.audio_sampling import EmbedSource
from domain.entities.track import Track

from ..normalization import normalize_artist_title


def track_to_row(track: Track) -> dict[str, Any]:
    """Return the SQLite column values for a track."""
    return {
        "id": track.id,
        "itunes_track_id": (track.external_id if track.source == "itunes" else None),
        "title": track.title,
        "artist": track.artist,
        "normalized_key": normalize_artist_title(track.artist, track.title),
        "album": track.album,
        "genre": track.genre,
        "duration_sec": track.duration_seconds,
        "release_year": track.release_year,
        "preview_url": track.preview_url,
        "artwork_url": track.artwork_url,
        "store_url": track.store_url,
        "bpm": track.bpm.value if track.bpm is not None else None,
        "camelot_key": track.key.notation if track.key is not None else None,
        "is_embedded": 1 if track.embedding is not None else 0,
        "source": track.source,
        "external_id": track.external_id,
        "isrc": track.isrc,
        "local_path": track.local_path,
        "embed_source": track.embed_source if track.embedding is not None else None,
        "muq_mulan_embedded": 1 if track.embedding is not None else 0,
        "muq_large_embedded": 0,
        "muq_embed_source": (
            (track.muq_embed_source or track.embed_source)
            if track.embedding is not None
            else None
        ),
    }


def _row_field(row: Mapping[str, Any], key: str) -> Any:
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def _none_if_blank(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return value


def _parse_style_tags(value: Any) -> tuple[str, ...]:
    if not isinstance(value, str):
        return ()
    text = value.strip()
    if not text:
        return ()
    try:
        parsed = json.loads(text)
    except ValueError:
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(
        item.strip() for item in parsed if isinstance(item, str) and item.strip()
    )


def row_to_track(row: Mapping[str, Any]) -> Track:
    """Build a domain track from a SQLite row, coercing legacy blank strings to None."""
    external_id = _none_if_blank(row["external_id"])
    itunes_id = _none_if_blank(row["itunes_track_id"])
    if external_id is None and itunes_id is not None:
        external_id = str(itunes_id)
    source = _none_if_blank(row["source"])
    return Track(
        id=row["id"],
        title=row["title"],
        artist=row["artist"],
        duration_seconds=_none_if_blank(row["duration_sec"]),
        bpm=_none_if_blank(row["bpm"]),
        key=_none_if_blank(row["camelot_key"]),
        genre=_none_if_blank(row["genre"]),
        release_year=_none_if_blank(row["release_year"]),
        isrc=_none_if_blank(row["isrc"]),
        preview_url=_none_if_blank(row["preview_url"]),
        artwork_url=_none_if_blank(row["artwork_url"]),
        album=_none_if_blank(row["album"]),
        store_url=_none_if_blank(row["store_url"]),
        source=str(source) if source is not None else "itunes",
        external_id=external_id,
        local_path=_none_if_blank(_row_field(row, "local_path")),
        is_embedded=bool(_row_field(row, "is_embedded")),
        embed_source=_none_if_blank(_row_field(row, "embed_source")),
        maest_embedded=bool(_row_field(row, "maest_embedded")),
        style_tags=_parse_style_tags(_row_field(row, "style_tags")),
        muq_mulan_embedded=bool(_row_field(row, "muq_mulan_embedded")),
        muq_large_embedded=bool(_row_field(row, "muq_large_embedded")),
        muq_embed_source=_none_if_blank(_row_field(row, "muq_embed_source")),
    )


def track_to_vector_row(
    track: Track,
    *,
    include_embed_source: bool = False,
    default_embed_source: EmbedSource | None = None,
) -> dict[str, Any]:
    """Return the LanceDB row for a track that already has an embedding."""
    if track.embedding is None:
        raise ValueError("track has no embedding")
    row: dict[str, Any] = {
        "id": track.id,
        "bpm": track.bpm.value if track.bpm is not None else None,
        "camelot_key": track.key.notation if track.key is not None else None,
        "genre": track.genre,
        "vector": list(track.embedding.values),
    }
    if include_embed_source:
        row["embed_source"] = (
            track.muq_embed_source or track.embed_source or default_embed_source
        )
    return row
