from __future__ import annotations

import pytest

from domain.taste_hygiene import (
    MAX_SEEDS_PER_LIKED_ARTIST,
    MIN_CORE_TASTE_DURATION_SECONDS,
    LikedArtistSeedCandidate,
    build_hygienic_artist_seed_weights,
    canonical_base_song_key,
    cap_liked_artist_seed_tracks,
    compute_representative_artist_score,
    is_non_core_taste_variant,
)


def test_min_core_taste_duration_constant() -> None:
    assert MIN_CORE_TASTE_DURATION_SECONDS == 90.0


@pytest.mark.parametrize(
    ("title", "duration"),
    [
        ("Short Stinger", 89.9),
        ("Opening Cue", 45.0),
        ("Strobe (Intro Edit)", 240.0),
        ("Strobe (Outro)", 240.0),
        ("Dream Interlude", 200.0),
        ("Radio Skit", 180.0),
        ("Track Commentary", 300.0),
        ("DJ Interview", 300.0),
        ("Vocal (Acoustic)", 220.0),
        ("Opus (Orchestral)", 360.0),
        ("Opus (Symphonic Version)", 360.0),
        ("Theme (Piano Version)", 220.0),
        ("Theme (Piano Mix)", 220.0),
        ("Session (Unplugged)", 220.0),
        ("Anthem (Acapella)", 180.0),
        ("Anthem (A Cappella)", 180.0),
        ("Track (Spoken Word)", 180.0),
        ("Anthem (Live)", 240.0),
        ("Anthem [Live]", 240.0),
        ("Anthem [Mixed]", 240.0),
        ("Anthem (Mixed)", 240.0),
        ("Club Track (Live at Ultra)", 300.0),
        ("Club Track - Live from Ibiza", 300.0),
        ("Summer (Continuous Mix)", 3600.0),
        ("Peak Megamix", 600.0),
        ("Late Night DJ Mix", 600.0),
        ("BBC Minimix", 300.0),
        ("Float (Ambient Mix)", 300.0),
        ("Float (Ambient Version)", 300.0),
        ("Sunset (Chillout Mix)", 300.0),
        ("Dawn (Downtempo Mix)", 300.0),
    ],
)
def test_is_non_core_taste_variant_true(title: str, duration: float) -> None:
    assert is_non_core_taste_variant(title, duration) is True


@pytest.mark.parametrize(
    ("title", "duration"),
    [
        ("Strobe (Radio Edit)", 210.0),
        ("Strobe (Original Mix)", 420.0),
        ("Strobe (Extended Mix)", 420.0),
        ("Strobe (Ben Hemsley Remix)", 330.0),
        ("Alive", 240.0),
        ("Deliverance", 280.0),
        ("Introvert", 250.0),
        ("Unspoken", 210.0),
        ("Exact Boundary", 90.0),
        ("Unknown Duration", None),
        ("Zero Duration", 0.0),
    ],
)
def test_is_non_core_taste_variant_false(title: str, duration: float | None) -> None:
    assert is_non_core_taste_variant(title, duration) is False


def test_canonical_base_song_key_dedups_versions_and_feat() -> None:
    k1 = canonical_base_song_key(
        "Armin van Buuren",
        "In and out of Love (feat. Sharon den Adel) [Ben Hemsley Extended Mix]",
    )
    k2 = canonical_base_song_key(
        "Armin van Buuren",
        "In and out of Love (feat. Sharon den Adel) [Tai Woffinden Remix]",
    )
    k3 = canonical_base_song_key(
        "Armin van Buuren",
        "In and out of Love - Radio Edit",
    )
    assert k1 == k2 == k3 == "armin van buuren|in and out of love"

    # Fallback keeps original title if stripping would produce an empty key
    assert canonical_base_song_key("Artist", "(Extended Mix)") == "artist|extended mix"


def test_compute_representative_artist_score() -> None:
    with pytest.raises(ValueError, match="empty"):
        compute_representative_artist_score([])

    assert compute_representative_artist_score([72.4]) == 72.4
    assert compute_representative_artist_score([60.0, 80.0]) == 70.0
    # N=3 -> top max(2, ceil(1.5)) = 2 -> (90 + 80) / 2 = 85.0
    assert compute_representative_artist_score([20.0, 90.0, 80.0]) == 85.0
    # N=5 -> top max(2, ceil(2.5)) = 3 -> (95 + 85 + 75) / 3 = 85.0
    assert compute_representative_artist_score([10.0, 95.0, 20.0, 75.0, 85.0]) == 85.0


def test_build_hygienic_artist_seed_weights_filters_and_dedups() -> None:
    rows = [
        ("t1", "Armin", "In and out of Love (Original Mix)", 240.0),
        ("t2", "Armin", "In and out of Love (feat. Sharon) [Remix]", 260.0),
        ("t3", "Armin", "Blah Blah Blah", 180.0),
        ("t4", "Armin", "Festival Intro (Intro Edit)", 120.0),
        ("t5", "Armin", "Tiny Outro", 45.0),
    ]
    weights = build_hygienic_artist_seed_weights(rows, base_weight=2.0)

    assert set(weights.keys()) == {"t1", "t2", "t3"}
    assert weights["t1"] == pytest.approx(1.0)
    assert weights["t2"] == pytest.approx(1.0)
    assert weights["t3"] == pytest.approx(2.0)


def test_build_hygienic_artist_seed_weights_falls_back_when_all_non_core() -> None:
    rows = [
        ("t1", "Artist", "Suite (Intro Edit)", 60.0),
        ("t2", "Artist", "Suite [Mixed]", 75.0),
    ]
    weights = build_hygienic_artist_seed_weights(rows, base_weight=2.0)

    assert set(weights.keys()) == {"t1", "t2"}
    assert weights["t1"] == pytest.approx(1.0)
    assert weights["t2"] == pytest.approx(1.0)


def test_cap_liked_artist_seed_tracks_prefers_core_recency_and_tie_breaks() -> None:
    import dataclasses

    assert MAX_SEEDS_PER_LIKED_ARTIST == 12
    assert cap_liked_artist_seed_tracks(()) == ()
    assert cap_liked_artist_seed_tracks(
        (LikedArtistSeedCandidate("t1", "Solomun", "Track 1"),),
        max_per_artist=0,
    ) == ()

    sample = LikedArtistSeedCandidate(
        track_id="  t1  ",
        artist=" Solomun ",
        title=" Track 1 ",
        duration_seconds=240.0,
        created_at=" 2026-12-01T00:00:00Z ",
    )
    assert sample.track_id == "t1"
    assert sample.artist == "Solomun"
    assert sample.title == "Track 1"
    assert sample.created_at == "2026-12-01T00:00:00Z"
    with pytest.raises(dataclasses.FrozenInstanceError):
        sample.track_id = "other"  # type: ignore[misc]
    with pytest.raises(ValueError, match="max_per_artist"):
        cap_liked_artist_seed_tracks((sample,), max_per_artist=-1)
    with pytest.raises(TypeError, match="max_per_artist"):
        cap_liked_artist_seed_tracks((sample,), max_per_artist=True)  # type: ignore[arg-type]

    candidates = [
        # Non-core variant with newest timestamp should rank behind core tracks
        LikedArtistSeedCandidate(
            "nc-new", "SØNIN", "Track (Intro Edit)", 180.0, "2026-12-20T00:00:00Z"
        ),
        LikedArtistSeedCandidate(
            "nc-short", "Sonin", "Stinger", 60.0, "2026-12-19T00:00:00Z"
        ),
        # Core tracks with timestamps (DESC), then without (track_id ASC)
        LikedArtistSeedCandidate(
            "c-old", "SONIN", "Core Old", 240.0, "2026-11-01T00:00:00Z"
        ),
        LikedArtistSeedCandidate(
            "c-tie-b", "Sonin", "Core Tie B", 240.0, "2026-12-10T00:00:00Z"
        ),
        LikedArtistSeedCandidate(
            "c-tie-a", "Sonin", "Core Tie A", 240.0, "2026-12-10T00:00:00Z"
        ),
        LikedArtistSeedCandidate(
            "c-none-b", "Sonin", "Core None B", 240.0, None
        ),
        LikedArtistSeedCandidate(
            "c-none-a", "Sonin", "Core None A", 240.0, None
        ),
        # Duplicate track id ignored
        LikedArtistSeedCandidate(
            "c-tie-a", "Sonin", "Core Tie A", 240.0, "2026-12-10T00:00:00Z"
        ),
        # Second artist capped independently
        LikedArtistSeedCandidate(
            "other-1", "Bicep", "Glue", 260.0, "2026-12-05T00:00:00Z"
        ),
        LikedArtistSeedCandidate(
            "other-2", "Bicep", "Apricots", 240.0, "2026-12-06T00:00:00Z"
        ),
    ]

    assert cap_liked_artist_seed_tracks(candidates, max_per_artist=4) == (
        "c-tie-a",
        "c-tie-b",
        "c-old",
        "c-none-a",
        "other-2",
        "other-1",
    )

    # Falls through to non-core tracks if cap exceeds core count
    assert cap_liked_artist_seed_tracks(candidates, max_per_artist=6) == (
        "c-tie-a",
        "c-tie-b",
        "c-old",
        "c-none-a",
        "c-none-b",
        "nc-new",
        "other-2",
        "other-1",
    )

    # Default cap of 12 per artist
    fifteen = [
        LikedArtistSeedCandidate(f"t{i:02d}", "Artist", f"Song {i}", 240.0, None)
        for i in range(15)
    ]
    capped = cap_liked_artist_seed_tracks(fifteen)
    assert len(capped) == 12
    assert capped == tuple(f"t{i:02d}" for i in range(12))

