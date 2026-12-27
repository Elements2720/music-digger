"""Tests for pure-domain local embedded artwork contracts."""

from __future__ import annotations

import pytest

from domain.entities.analytics import ArtistSummary
from domain.interfaces import (
    ALLOWED_ARTWORK_MEDIA_TYPES,
    EmbeddedArtwork,
    ILocalArtworkReader,
)


def test_embedded_artwork_validation_and_immutability() -> None:
    assert (
        frozenset({"image/jpeg", "image/png", "image/webp"})
        == ALLOWED_ARTWORK_MEDIA_TYPES
    )
    art = EmbeddedArtwork(
        data=b"\xff\xd8\xff\xe0", media_type="image/jpeg", etag='"abc123"'
    )
    assert art.data == b"\xff\xd8\xff\xe0"
    assert art.media_type == "image/jpeg"
    assert art.etag == '"abc123"'

    with pytest.raises(TypeError, match="data"):
        EmbeddedArtwork(
            data="not-bytes",  # type: ignore[arg-type]
            media_type="image/jpeg",
            etag='"a"',
        )
    with pytest.raises(ValueError, match="data"):
        EmbeddedArtwork(data=b"", media_type="image/jpeg", etag='"a"')
    with pytest.raises(ValueError, match="media_type"):
        EmbeddedArtwork(data=b"abc", media_type="image/svg+xml", etag='"a"')
    with pytest.raises(TypeError, match="media_type"):
        EmbeddedArtwork(
            data=b"abc",
            media_type=123,  # type: ignore[arg-type]
            etag='"a"',
        )
    with pytest.raises(ValueError, match="etag"):
        EmbeddedArtwork(data=b"abc", media_type="image/png", etag="   ")
    with pytest.raises(TypeError, match="etag"):
        EmbeddedArtwork(
            data=b"abc",
            media_type="image/png",
            etag=123,  # type: ignore[arg-type]
        )


def test_local_artwork_reader_is_abstract() -> None:
    with pytest.raises(TypeError):
        ILocalArtworkReader()  # type: ignore[abstract]


def test_artist_summary_fallback_artwork_track_id() -> None:
    default_summary = ArtistSummary("Local DJ", 2, 2, ("Techno",), ("local",))
    assert default_summary.fallback_artwork_track_id is None

    with_fallback = ArtistSummary(
        "Local DJ",
        2,
        2,
        ("Techno",),
        ("local",),
        fallback_artwork_track_id="local:abc123",
    )
    assert with_fallback.fallback_artwork_track_id == "local:abc123"

    with pytest.raises(ValueError, match="fallback_artwork_track_id"):
        ArtistSummary(
            "Local DJ",
            2,
            2,
            ("Techno",),
            ("local",),
            fallback_artwork_track_id="   ",
        )
