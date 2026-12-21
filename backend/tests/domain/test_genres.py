from __future__ import annotations

from types import MappingProxyType

import pytest

from domain.entities.search import SearchFilter
from domain.entities.track import Track
from domain.genres import (
    BROAD_ELECTRONIC_ONLY_TOKENS,
    ELECTRONIC_ALLOWED_GENRE_TOKENS,
    NON_ELECTRONIC_BLOCKED_GENRE_TOKENS,
    SOURCE_TRUST_RANK,
    TECHNO_SUBGENRE_PRESETS,
    TRUSTED_SEED_SOURCES,
    UNTRUSTED_DISCOVERY_SOURCES,
    artist_matches_name_pattern,
    artist_matches_query,
    classify_fetched_track,
    genre_matches_token_or_family,
    is_corrupted_artist_name,
    is_trusted_seed_source,
    seed_source_rank,
    track_matches_genre_guard,
    track_matches_year,
)


def test_genre_presets_and_tokens_defined() -> None:
    assert "Techno" in TECHNO_SUBGENRE_PRESETS
    assert "Melodic Techno" in TECHNO_SUBGENRE_PRESETS
    assert "techno" in ELECTRONIC_ALLOWED_GENRE_TOKENS
    assert "pop" in NON_ELECTRONIC_BLOCKED_GENRE_TOKENS
    assert "rock" in NON_ELECTRONIC_BLOCKED_GENRE_TOKENS


def test_track_matches_genre_guard_allowed_list() -> None:
    assert track_matches_genre_guard(
        "Peak Time Techno", allowed_genres=("Techno", "House")
    )
    assert track_matches_genre_guard("Deep House", allowed_genres=("Techno", "House"))
    assert not track_matches_genre_guard("Pop", allowed_genres=("Techno", "House"))
    assert not track_matches_genre_guard(None, allowed_genres=("Techno", "House"))
    assert not track_matches_genre_guard("", allowed_genres=("Techno", "House"))


def test_track_matches_genre_guard_electronic_only() -> None:
    assert track_matches_genre_guard("Techno", electronic_only=True)
    assert track_matches_genre_guard("Tech House", electronic_only=True)
    assert track_matches_genre_guard("Melodic Trance", electronic_only=True)
    assert not track_matches_genre_guard("Pop / Rock", electronic_only=True)
    assert not track_matches_genre_guard("Hip-Hop / Rap", electronic_only=True)
    assert not track_matches_genre_guard("Ambient", electronic_only=True)
    assert not track_matches_genre_guard("Downtempo Chill", electronic_only=True)
    assert not track_matches_genre_guard("Meditation & New Age", electronic_only=True)
    # Explicit allowed_genres still works even for ambient
    assert track_matches_genre_guard("Ambient", allowed_genres=("Ambient",))
    # None/blank preserves local rips
    assert track_matches_genre_guard(None, electronic_only=True)
    assert track_matches_genre_guard("", electronic_only=True)


def test_track_matches_year() -> None:
    assert track_matches_year(2021, min_year=2018, max_year=2023)
    assert not track_matches_year(2015, min_year=2018)
    assert not track_matches_year(2025, max_year=2023)
    assert track_matches_year(None, min_year=2018, reject_none_on_filter=False)
    assert not track_matches_year(None, min_year=2018, reject_none_on_filter=True)


def test_search_filter_year_and_genres() -> None:
    sf = SearchFilter(min_year=2018, max_year=2024, genres=("Techno", "House"))
    assert sf.min_year == 2018
    assert sf.max_year == 2024
    assert sf.genres == ("Techno", "House")

    t1 = Track(
        id="t1",
        title="Track 1",
        artist="Artist",
        release_year=2020,
        genre="Peak Time Techno",
    )
    t2 = Track(
        id="t2",
        title="Track 2",
        artist="Artist",
        release_year=2015,
        genre="Peak Time Techno",
    )
    t3 = Track(
        id="t3", title="Track 3", artist="Artist", release_year=2021, genre="Rock"
    )

    assert sf.matches(t1)
    assert not sf.matches(t2)  # too old
    assert not sf.matches(t3)  # wrong genre


def test_search_filter_rejects_inverted_year() -> None:
    with pytest.raises(
        ValueError, match="min_year must be less than or equal to max_year"
    ):
        SearchFilter(min_year=2025, max_year=2020)


def test_genre_matches_token_or_family() -> None:
    assert genre_matches_token_or_family("Melodic Techno", ("Techno",))
    assert genre_matches_token_or_family("Hard Techno", ("Techno",))
    assert genre_matches_token_or_family("Deep House", ("House",))
    assert not genre_matches_token_or_family("Dance", ("Techno",))
    assert not genre_matches_token_or_family(
        "Melodic Techno", ("Techno",), exact_only=True
    )
    assert genre_matches_token_or_family("Techno", ("Techno",), exact_only=True)


def test_trust_sources_classification() -> None:
    for src in (
        "user",
        "liked-artist",
        "local-library",
        "llm",
        "deezer",
        "user-approved-review",
        "itunes-crawl",
    ):
        assert src in TRUSTED_SEED_SOURCES
        assert is_trusted_seed_source(src) is True
    for src in ("itunes-snowball", "unknown", None, "", "random-source"):
        if src:
            assert src not in TRUSTED_SEED_SOURCES
        assert is_trusted_seed_source(src) is False
    assert "itunes-snowball" in UNTRUSTED_DISCOVERY_SOURCES
    assert "itunes-crawl" not in UNTRUSTED_DISCOVERY_SOURCES
    assert "dance" in BROAD_ELECTRONIC_ONLY_TOKENS
    assert "electronic" in BROAD_ELECTRONIC_ONLY_TOKENS


def test_source_trust_rank_ordering_and_immutability() -> None:
    assert isinstance(SOURCE_TRUST_RANK, MappingProxyType)
    with pytest.raises(TypeError):
        SOURCE_TRUST_RANK["user"] = 0  # type: ignore[index]

    assert (
        seed_source_rank("user")
        > seed_source_rank("liked-artist")
        > seed_source_rank("local-library")
        > seed_source_rank("dj-set")
        > seed_source_rank("user-approved-review")
        > seed_source_rank("liked-related")
        > seed_source_rank("deezer-graph")
        == seed_source_rank("deezer")
        > seed_source_rank("llm")
        > seed_source_rank("itunes-crawl")
        > seed_source_rank("itunes-snowball")
        > seed_source_rank("unknown")
        == 0
    )
    assert seed_source_rank("  USER ") == 100
    assert seed_source_rank(None) == 0
    assert seed_source_rank("unrecognized-source") == 0


def test_artist_matches_query_group_names_and_remixes() -> None:
    assert artist_matches_query("Above & Beyond", "Sun & Moon", "Above & Beyond")
    assert artist_matches_query(
        "Earth, Wind & Fire", "September", "Earth, Wind & Fire"
    )
    assert artist_matches_query(
        "Dua Lipa", "Houdini (Adam Beyer Remix)", "Adam Beyer"
    )
    assert artist_matches_query("Guy J.", "Track", "Guy J") is True
    assert artist_matches_query("Dok&Martin", "Track", "Dok & Martin") is True
    assert artist_matches_query("Basil O'Glue", "Track", "Basil o Glue") is True
    assert not artist_matches_query("Colton Dixon", "Through All of It", "Time")


def test_classify_fetched_track_precedence_and_blocked_tokens() -> None:
    assert classify_fetched_track(
        "Colton Dixon", "Through All of It", "Techno", 2022, query_artist="Time"
    ) == ("reject", "artist_mismatch")

    for bad_genre in ("Pop", "Modern Dancehall", "African Dancehall", "CCM", "Holiday"):
        assert classify_fetched_track(
            "Artist", "Track", bad_genre, 2022, electronic_only=True
        ) == ("reject", "blocked_genre")

    # Known old year -> reject even for untrusted
    assert classify_fetched_track(
        "Artist", "Track", "Techno", 2010, trusted_artist=False, min_year=2018
    ) == ("reject", "year_before_min")

    # Missing year -> review for untrusted when min_year active
    assert classify_fetched_track(
        "Artist", "Track", "Techno", None, trusted_artist=False, min_year=2018
    ) == ("review", "missing_year_untrusted")

    # Known specific off-allowlist genre -> reject
    assert classify_fetched_track(
        "Artist",
        "Track",
        "Trance",
        2022,
        trusted_artist=False,
        electronic_only=True,
        allowed_genres=("Techno",),
    ) == ("reject", "off_allowlist_genre")

    # Broad Dance from untrusted with allowlist ("Techno",) -> review, NOT reject!
    assert classify_fetched_track(
        "Artist",
        "Track",
        "Dance",
        2022,
        trusted_artist=False,
        electronic_only=True,
        allowed_genres=("Techno",),
    ) == ("review", "broad_electronic_untrusted")

    # Broad / missing genre from untrusted under electronic_only -> review
    assert classify_fetched_track(
        "Artist", "Track", "Electronic", 2022, trusted_artist=False, electronic_only=True
    ) == ("review", "broad_electronic_untrusted")
    assert classify_fetched_track(
        "Artist", "Track", None, 2022, trusted_artist=False, electronic_only=True
    ) == ("review", "missing_genre_untrusted")

    # Specific club subgenre from untrusted -> accept
    assert classify_fetched_track(
        "Artist",
        "Track",
        "Melodic Techno",
        2022,
        trusted_artist=False,
        electronic_only=True,
        allowed_genres=("Techno",),
    ) == ("accept", "accepted")

    # Trusted artist with broad Dance -> accept
    assert classify_fetched_track(
        "Solomun", "Track", "Dance", 2022, trusted_artist=True, electronic_only=True
    ) == ("accept", "accepted")

    # Opt-outs: strict_review_broad_electronic=False and all-genres mode
    assert classify_fetched_track(
        "Artist",
        "Track",
        "Dance",
        2022,
        trusted_artist=False,
        electronic_only=True,
        strict_review_broad_electronic=False,
    ) == ("accept", "accepted")
    assert classify_fetched_track(
        "Artist",
        "Track",
        "Pop",
        2022,
        trusted_artist=False,
        electronic_only=False,
        allowed_genres=(),
        strict_review_broad_electronic=False,
    ) == ("accept", "accepted")


def test_name_junk_patterns() -> None:
    assert is_corrupted_artist_name("Fur) [Mixed")
    assert not is_corrupted_artist_name("Above & Beyond")
    assert artist_matches_name_pattern("Lo-Fi Karaoke", (), "non_club_keywords")
    assert artist_matches_name_pattern(
        "Some Artist", ("Track (Slowed + Reverb)",), "slowed_slop"
    )
    assert artist_matches_name_pattern("Bad) [Name", (), "all_junk")


def test_trusted_seed_sources_include_graph_liked_related_and_dj_set() -> None:
    for src in ("deezer-graph", "liked-related", "dj-set", "deezer"):
        assert src in TRUSTED_SEED_SOURCES
        assert is_trusted_seed_source(src) is True
    assert is_trusted_seed_source("deezer-chart:electronic") is False


def test_indie_dance_accepted_while_plain_indie_stays_blocked() -> None:
    assert "indie dance" in ELECTRONIC_ALLOWED_GENRE_TOKENS
    assert (
        classify_fetched_track(
            "Solomun",
            "Track",
            "Indie Dance",
            2023,
            trusted_artist=True,
            electronic_only=True,
        )
        == ("accept", "accepted")
    )
    assert track_matches_genre_guard("Indie Dance", electronic_only=True) is True
    assert (
        classify_fetched_track(
            "Band",
            "Song",
            "Indie Rock",
            2023,
            trusted_artist=True,
            electronic_only=True,
        )
        == ("reject", "blocked_genre")
    )

