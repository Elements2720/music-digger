"""Tests for collaborator and remixer parsing."""

from __future__ import annotations

import pytest

from data.datasources.remote.artist_parser import parse_collaborators


@pytest.mark.parametrize(
    ("artist", "title", "expected"),
    [
        ("Solomun", "Home", ("Solomun",)),
        ("Tale Of Us & Mind Against", "Monument", ("Tale Of Us", "Mind Against")),
        ("Miss Monique, Argy", "Neon Nights", ("Miss Monique", "Argy")),
        ("Argy feat. omnya", "Aria", ("Argy", "omnya")),
        ("Argy ft. omnya", "Aria", ("Argy", "omnya")),
        ("Solomun x Keinemusik", "Pair", ("Solomun", "Keinemusik")),
        ("Vintage Culture", "Neon Brown (Mau P Remix)", ("Mau P", "Vintage Culture")),
        ("Anyma", "Explore (Chris Lake Remix)", ("Chris Lake", "Anyma")),
        ("Anyma", "Explore [Argy Remix]", ("Argy", "Anyma")),
        ("Boris Brejcha", "Gravity - Space 92 Remix", ("Space 92", "Boris Brejcha")),
        (
            "Nina Kraviz",
            "Skyscrapers (feat. John Summit)",
            ("John Summit", "Nina Kraviz"),
        ),
        ("Rüfüs Du Sol", "Sundream", ("Rüfüs Du Sol",)),
        (
            "Base Artist",
            "Track (Anyma x Layton Giordani Extended Mix)",
            ("Anyma", "Layton Giordani", "Base Artist"),
        ),
        (
            "Base Artist",
            "Track (Konstantin Sibold, ZAC, CARMEE Remix)",
            ("Konstantin Sibold", "ZAC", "CARMEE", "Base Artist"),
        ),
        (
            "Base Artist",
            "Track (Artist A + Artist B Dub Mix)",
            ("Artist A", "Artist B", "Base Artist"),
        ),
        (
            "Base Artist",
            "Track (Artist A; Artist B Club Edit)",
            ("Artist A", "Artist B", "Base Artist"),
        ),
        (
            "Base Artist",
            "Track (Artist A | Artist B Acoustic Mix)",
            ("Artist A", "Artist B", "Base Artist"),
        ),
        (
            "Base Artist",
            "Track - Solomun Radio Edit",
            ("Solomun", "Base Artist"),
        ),
        (
            "Base Artist",
            "Track (Artist A Original Extended Mix)",
            ("Artist A", "Base Artist"),
        ),
        (
            "Base Artist",
            "Track (Artist A Instrumental VIP Remix)",
            ("Artist A", "Base Artist"),
        ),
        (
            "Buena Vista Social Club",
            "Chan Chan",
            ("Buena Vista Social Club",),
        ),
    ],
)
def test_parse_collaborators_extracts_expected_names(
    artist: str,
    title: str,
    expected: tuple[str, ...],
) -> None:
    assert parse_collaborators(artist, title) == expected


def test_parse_collaborators_deduplicates_case_insensitively() -> None:
    names = parse_collaborators("Solomun & solomun", "Home (Solomun Remix)")
    assert names == ("Solomun",)


def test_parse_collaborators_rejects_wrong_types() -> None:
    with pytest.raises(TypeError, match="artist_name"):
        parse_collaborators(123)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="track_title"):
        parse_collaborators("A", 1)  # type: ignore[arg-type]


def test_parse_collaborators_handles_nested_brackets_with_and_generic_tokens() -> None:
    # Nested/unmatched brackets must never leak fragments like "Fur) [Mixed"
    names = parse_collaborators("Fur) [Mixed", "Track (Single) [Club Mix]")
    assert all(")" not in n and "[" not in n and "]" not in n and "(" not in n for n in names)
    assert "Single" not in names
    assert "Club" not in names

    # "with" outside brackets in title must not split title into collaborators
    assert parse_collaborators("Some DJ", "Dancing with Her") == ("Some DJ",)
    # Whole-group "&" name when not followed by clear feat/collab split stays clean
    assert parse_collaborators("Above & Beyond", "Sun & Moon (Club Mix)") == (
        "Above & Beyond",
    ) or "Above & Beyond" in parse_collaborators("Above & Beyond", "Sun & Moon (Club Mix)")
