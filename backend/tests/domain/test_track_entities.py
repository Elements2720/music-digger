from __future__ import annotations

import dataclasses

import pytest

from domain.entities.track import (
    AudioBuffer,
    LikedTrack,
    SeedArtist,
    Track,
    TrackReference,
    TrackVibe,
)
from domain.value_objects.audio_features import (
    BPM,
    CamelotKey,
    EmbeddingVector,
    TimeRange,
)


def test_track_minimal_construction_and_defaults() -> None:
    track = Track(id="track-1", title="Strobe", artist="deadmau5")
    assert track.id == "track-1"
    assert track.track_id == "track-1"
    assert track.display_name == "deadmau5 - Strobe"
    assert track.duration_seconds is None
    assert track.duration is None
    assert track.bpm is None
    assert track.key is None
    assert track.genre is None
    assert track.release_year is None
    assert track.isrc is None
    assert track.preview_url is None
    assert track.artwork_url is None
    assert track.source == "unknown"
    assert track.external_id is None
    assert track.embedding is None


def test_track_normalizes_raw_bpm_and_key() -> None:
    track = Track(id="t", title="Title", artist="Artist", bpm=128.0, key="8a")
    assert track.bpm == BPM(128.0)
    assert track.key == CamelotKey("8A")


def test_track_accepts_full_metadata() -> None:
    embedding = EmbeddingVector((0.1, 0.2, 0.3))
    track = Track(
        id="t",
        title="Title",
        artist="Artist",
        duration_seconds=360,
        bpm=BPM(124.0),
        key=CamelotKey("11B"),
        genre="Melodic Techno",
        release_year=2024,
        isrc="US1234567890",
        preview_url="https://example.test/preview.m4a",
        artwork_url="https://example.test/art.jpg",
        album="Album",
        store_url="https://example.test/store",
        source="itunes",
        external_id="12345",
        embedding=embedding,
    )
    assert track.duration_seconds == 360.0
    assert track.bpm == BPM(124.0)
    assert track.key == CamelotKey("11B")
    assert track.genre == "Melodic Techno"
    assert track.release_year == 2024
    assert track.album == "Album"
    assert track.store_url == "https://example.test/store"
    assert track.embedding == embedding


def test_track_rejects_blank_optional_strings() -> None:
    for field in ("album", "store_url"):
        with pytest.raises(ValueError, match=field):
            Track(id="t", title="Title", artist="Artist", **{field: "  "})  # type: ignore[arg-type]


def test_track_with_embedding_returns_a_new_entity() -> None:
    track = Track(id="t", title="Title", artist="Artist")
    embedding = EmbeddingVector((0.5, 0.5))
    updated = track.with_embedding(embedding)
    assert updated is not track
    assert updated.embedding == embedding
    assert track.embedding is None


def test_track_with_embedding_rejects_non_embedding() -> None:
    with pytest.raises(TypeError, match="EmbeddingVector"):
        Track(id="t", title="Title", artist="Artist").with_embedding((1.0, 2.0))  # type: ignore[arg-type]


def test_track_is_embedded_validation_and_with_embedding() -> None:
    bare = Track(id="t", title="Title", artist="Artist")
    assert bare.is_embedded is False

    with pytest.raises(TypeError, match="is_embedded"):
        Track(id="t", title="Title", artist="Artist", is_embedded="yes")  # type: ignore[arg-type]

    emb = EmbeddingVector((0.1, 0.2))
    with_ctor_emb = Track(id="t", title="Title", artist="Artist", embedding=emb)
    assert with_ctor_emb.is_embedded is True

    via_helper = bare.with_embedding(emb)
    assert via_helper.is_embedded is True
    assert bare.is_embedded is False


def test_track_is_immutable() -> None:
    track = Track(id="t", title="Title", artist="Artist")
    with pytest.raises(dataclasses.FrozenInstanceError):
        track.title = "Other"  # type: ignore[misc]


@pytest.mark.parametrize(
    "field",
    ["id", "title", "artist"],
)
def test_track_rejects_empty_required_strings(field: str) -> None:
    values = {"id": "t", "title": "Title", "artist": "Artist"}
    values[field] = "  "
    with pytest.raises(ValueError, match=field):
        Track(**values)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("duration_seconds", 0),
        ("duration_seconds", -1),
        ("release_year", 1899),
        ("release_year", 2101),
        ("bpm", 300),
        ("key", "13A"),
        ("genre", " "),
        ("source", ""),
    ],
)
def test_track_rejects_invalid_values(field: str, value: object) -> None:
    kwargs: dict[str, object] = {"id": "t", "title": "Title", "artist": "Artist"}
    kwargs[field] = value
    with pytest.raises((TypeError, ValueError)):
        Track(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("duration_seconds", "300"),
        ("release_year", True),
        ("bpm", "128"),
        ("key", 8),
        ("embedding", (1.0, 2.0)),
    ],
)
def test_track_rejects_wrong_types(field: str, value: object) -> None:
    kwargs: dict[str, object] = {"id": "t", "title": "Title", "artist": "Artist"}
    kwargs[field] = value
    with pytest.raises(TypeError):
        Track(**kwargs)  # type: ignore[arg-type]


def test_seed_artist_defaults_and_priority_boundaries() -> None:
    seed = SeedArtist(name="Adam Beyer", priority_score=0.9, category="electronic")
    assert seed.status == "pending"
    assert seed.source == "llm"
    assert seed.external_id is None
    assert seed.is_pending
    assert SeedArtist("A", 0.0, "general").priority_score == 0.0
    assert SeedArtist("B", 1.0, "general").priority_score == 1.0


def test_seed_artist_accepts_optional_external_id() -> None:
    seed = SeedArtist(
        "Solomun",
        0.9,
        "electronic",
        source="deezer-graph",
        external_id="42",
    )
    assert seed.external_id == "42"
    with pytest.raises(TypeError):
        SeedArtist("Solomun", 0.9, "electronic", external_id=42)  # type: ignore[arg-type]


def test_seed_artist_with_status_returns_a_new_entity() -> None:
    seed = SeedArtist("Adam Beyer", 0.9, "electronic")
    fetched = seed.with_status("fetched")
    assert fetched is not seed
    assert fetched.status == "fetched"
    assert seed.status == "pending"
    assert not fetched.is_pending


@pytest.mark.parametrize("score", [-0.01, 1.01, float("nan"), float("inf")])
def test_seed_artist_rejects_invalid_priority(score: float) -> None:
    with pytest.raises(ValueError):
        SeedArtist("Artist", score, "electronic")


@pytest.mark.parametrize("score", ["0.5", None, True])
def test_seed_artist_rejects_non_numeric_priority(score: object) -> None:
    with pytest.raises(TypeError):
        SeedArtist("Artist", score, "electronic")  # type: ignore[arg-type]


@pytest.mark.parametrize("category", ["rock", "Electronic", "", None])
def test_seed_artist_rejects_invalid_category(category: object) -> None:
    with pytest.raises(ValueError):
        SeedArtist("Artist", 0.5, category)  # type: ignore[arg-type]


@pytest.mark.parametrize("status", ["done", "PENDING", "", None])
def test_seed_artist_rejects_invalid_status(status: object) -> None:
    with pytest.raises(ValueError):
        SeedArtist("Artist", 0.5, "electronic", status=status)  # type: ignore[arg-type]


def test_seed_artist_rejects_empty_name_and_source() -> None:
    with pytest.raises(ValueError, match="name"):
        SeedArtist(" ", 0.5, "electronic")
    with pytest.raises(ValueError, match="source"):
        SeedArtist("Artist", 0.5, "electronic", source=" ")


def test_audio_buffer_valid_and_normalizes_bytearrays() -> None:
    buffer = AudioBuffer(pcm_bytes=b"\x00\x01\x02\x03", sample_rate=48_000)
    assert buffer.pcm_bytes == b"\x00\x01\x02\x03"
    assert buffer.sample_rate == 48_000
    assert buffer.size_bytes == 4

    from_bytearray = AudioBuffer(pcm_bytes=bytearray(b"\x01\x02"), sample_rate=44_100)  # type: ignore[arg-type]
    assert from_bytearray.pcm_bytes == b"\x01\x02"
    assert isinstance(from_bytearray.pcm_bytes, bytes)

    from_memoryview = AudioBuffer(pcm_bytes=memoryview(b"\x03\x04"), sample_rate=44_100)  # type: ignore[arg-type]
    assert from_memoryview.pcm_bytes == b"\x03\x04"


@pytest.mark.parametrize("pcm", [b"", bytearray(), memoryview(b"")])
def test_audio_buffer_rejects_empty_pcm(pcm: object) -> None:
    with pytest.raises(ValueError, match="pcm_bytes must not be empty"):
        AudioBuffer(pcm_bytes=pcm, sample_rate=48_000)  # type: ignore[arg-type]


@pytest.mark.parametrize("pcm", ["abc", 123, None])
def test_audio_buffer_rejects_non_bytes_pcm(pcm: object) -> None:
    with pytest.raises(TypeError, match="pcm_bytes"):
        AudioBuffer(pcm_bytes=pcm, sample_rate=48_000)  # type: ignore[arg-type]


@pytest.mark.parametrize("sample_rate", [0, -1])
def test_audio_buffer_rejects_non_positive_sample_rate(sample_rate: int) -> None:
    with pytest.raises(ValueError, match="sample_rate must be positive"):
        AudioBuffer(pcm_bytes=b"\x00", sample_rate=sample_rate)


@pytest.mark.parametrize("sample_rate", ["48000", 48000.0, True, None])
def test_audio_buffer_rejects_non_integer_sample_rate(sample_rate: object) -> None:
    with pytest.raises(TypeError, match="sample_rate"):
        AudioBuffer(pcm_bytes=b"\x00", sample_rate=sample_rate)  # type: ignore[arg-type]


def test_track_reference_valid_and_confidence_bounds() -> None:
    reference = TrackReference(
        artist="Bicep",
        title="Glue",
        timestamp=TimeRange(120.0, 180.0),
        confidence=0.9,
    )
    assert reference.display_name == "Bicep - Glue"
    assert reference.timestamp == TimeRange(120.0, 180.0)
    assert TrackReference("A", "T", confidence=0.0).confidence == 0.0
    assert TrackReference("A", "T", confidence=1.0).confidence == 1.0


@pytest.mark.parametrize("confidence", [-0.01, 1.01, float("nan")])
def test_track_reference_rejects_invalid_confidence(confidence: float) -> None:
    with pytest.raises(ValueError):
        TrackReference("A", "T", confidence=confidence)


def test_track_reference_rejects_bad_types() -> None:
    with pytest.raises(ValueError, match="artist"):
        TrackReference(" ", "T")
    with pytest.raises(ValueError, match="title"):
        TrackReference("A", " ")
    with pytest.raises(TypeError, match="timestamp"):
        TrackReference("A", "T", timestamp=(0.0, 10.0))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="confidence"):
        TrackReference("A", "T", confidence="0.5")  # type: ignore[arg-type]


def test_track_vibe_normalizes_and_deduplicates_tags() -> None:
    vibe = TrackVibe(
        tags=(" Peak Time ", "peak time", "Melodic", "melodic", "Driving"),
        mood="Euphoric",
        energy=0.85,
        description="  Big room closer.  ",
    )
    assert vibe.tags == ("Peak Time", "Melodic", "Driving")
    assert vibe.mood == "Euphoric"
    assert vibe.energy == 0.85
    assert vibe.description == "Big room closer."


def test_track_vibe_allows_empty_tags_and_description() -> None:
    vibe = TrackVibe(tags=(), mood="Dark", energy=0.2)
    assert vibe.tags == ()
    assert vibe.description == ""


@pytest.mark.parametrize("energy", [-0.01, 1.01, float("nan")])
def test_track_vibe_rejects_invalid_energy(energy: float) -> None:
    with pytest.raises(ValueError):
        TrackVibe(tags=(), mood="Dark", energy=energy)


def test_track_vibe_rejects_bad_types() -> None:
    with pytest.raises(ValueError, match="mood"):
        TrackVibe(tags=(), mood=" ", energy=0.5)
    with pytest.raises(ValueError, match="tag"):
        TrackVibe(tags=("ok", " "), mood="Dark", energy=0.5)
    with pytest.raises(TypeError, match="tags"):
        TrackVibe(tags="peak-time", mood="Dark", energy=0.5)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="energy"):
        TrackVibe(tags=(), mood="Dark", energy="0.5")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="description"):
        TrackVibe(tags=(), mood="Dark", energy=0.5, description=1)  # type: ignore[arg-type]


def test_track_reference_supports_point_start_seconds_and_derives_from_timestamp() -> None:
    point_ref = TrackReference(
        artist="Solomun",
        title="Eternity",
        start_seconds=270.0,
    )
    assert point_ref.timestamp is None
    assert point_ref.start_seconds == 270.0
    assert point_ref.confidence == 1.0

    # Positional 4-arg and 5-arg backwards compatibility
    pos4 = TrackReference("Solomun", "Eternity", None, 0.75)
    assert pos4.confidence == 0.75
    assert pos4.start_seconds is None
    pos5 = TrackReference("Solomun", "Eternity", None, 0.75, 185.5)
    assert pos5.start_seconds == 185.5

    # Auto-derived from TimeRange when start_seconds is omitted
    ranged = TrackReference("Bicep", "Glue", timestamp=TimeRange(120.0, 180.0))
    assert ranged.start_seconds == 120.0

    with pytest.raises(ValueError, match="start_seconds"):
        TrackReference("A", "T", start_seconds=-0.1)
    with pytest.raises(ValueError, match="start_seconds"):
        TrackReference("A", "T", start_seconds=float("nan"))
    with pytest.raises(TypeError, match="start_seconds"):
        TrackReference("A", "T", start_seconds="120")  # type: ignore[arg-type]


def test_nordic_and_latin_ligature_normalization() -> None:
    from domain._validation import normalize_artist_key, normalize_track_key

    assert normalize_artist_key("SØNIN") == "sonin"
    assert normalize_artist_key("Øostil") == "oostil"
    assert normalize_artist_key("Łukasz") == "lukasz"
    assert normalize_artist_key("Æ:THER") == "ae ther"
    assert normalize_artist_key("Œuvre") == "oeuvre"
    assert normalize_artist_key("Đorđe") == "dorde"
    assert normalize_artist_key("Ðorðe") == "dorde"
    assert normalize_artist_key("Þór") == "thor"
    assert normalize_artist_key("Straße") == "strasse"
    assert normalize_track_key("SØNIN", "Æ:THER") == "sonin|ae ther"


def test_similar_artist_match_and_new_analytics_entities_and_errors() -> None:
    import data.errors as data_errors
    import domain.errors as domain_errors
    from domain.entities import (
        ArtistLivePreviewResult,
        ArtistPreviewTrack,
        ArtistSummary,
        IndexQueueArtistItem,
        IndexQueuePreviewResult,
        MalformedSeedsPurgeResult,
        RelatedArtistCandidate,
        SimilarArtistMatch,
        SimilarArtistsResult,
    )

    match = SimilarArtistMatch(
        artist="Stephan Bodzin",
        similarity_percent=91.4,
        track_count=12,
        embedded_count=10,
        genres=("Melodic Techno",),
        bpm_min=122.0,
        bpm_max=126.0,
        year_min=2019,
        year_max=2024,
        is_liked=True,
    )
    assert match.artist == "Stephan Bodzin"
    assert match.similarity_percent == 91.4

    sim_res = SimilarArtistsResult(
        seed_artists=("Solomun",),
        seed_tracks_used=8,
        items=(match,),
    )
    assert sim_res.seed_tracks_used == 8
    assert sim_res.items == (match,)

    with pytest.raises(ValueError, match="artwork_url"):
        ArtistSummary(
            artist="A",
            track_count=1,
            embedded_count=1,
            genres=(),
            sources=(),
            artwork_url="   ",
        )
    with pytest.raises(ValueError, match="unknown_year_count"):
        ArtistSummary(
            artist="A",
            track_count=1,
            embedded_count=1,
            genres=(),
            sources=(),
            unknown_year_count=-1,
        )
    with pytest.raises(ValueError, match="unknown_genre_count"):
        ArtistSummary(
            artist="A",
            track_count=1,
            embedded_count=1,
            genres=(),
            sources=(),
            unknown_genre_count=-1,
        )

    purge_res = MalformedSeedsPurgeResult(10, 3, ("Bad) [1",))
    assert purge_res.scanned == 10
    assert purge_res.removed_seeds == 3
    assert purge_res.purged == 3
    assert purge_res.sample_names == ("Bad) [1",)

    prev_track = ArtistPreviewTrack(
        id="itunes:100",
        title="Eternity",
        artist="Solomun",
        disposition="accept",
        reason="accepted",
        genre="Melodic Techno",
        release_year=2024,
        preview_url="https://cdn.test/eternity.m4a",
    )
    live_prev = ArtistLivePreviewResult(
        artist="Solomun",
        tracks=(prev_track,),
        accepted_count=1,
        review_count=0,
        rejected_count=0,
        related_artists=("Adriatique",),
    )
    assert live_prev.tracks[0].preview_url == "https://cdn.test/eternity.m4a"
    assert live_prev.related_artists == ("Adriatique",)

    cand = RelatedArtistCandidate(
        artist="Adriatique",
        priority_score=0.92,
        matched_roots=("Solomun",),
        source="liked-related",
    )
    assert cand.artist == "Adriatique"
    assert cand.matched_roots == ("Solomun",)

    q_item = IndexQueueArtistItem(artist="Solomun", track_count=4, is_liked=True)
    q_prev = IndexQueuePreviewResult(4, 1, (q_item,))
    assert q_prev.total_tracks == 4
    assert q_prev.total_artists == 1
    assert q_prev.artists == (q_item,)

    assert issubclass(domain_errors.ArtistBlacklistedError, ValueError)
    assert issubclass(domain_errors.ProviderNotFoundError, domain_errors.ProviderError)
    assert data_errors.ProviderNotFoundError is domain_errors.ProviderNotFoundError


def test_track_embed_source_validation_and_with_embedding() -> None:
    bare = Track(id="t", title="Title", artist="Artist")
    assert bare.embed_source is None

    for source in ("preview", "local_core", "local_segment"):
        t = Track(id="t", title="Title", artist="Artist", embed_source=source)
        assert t.embed_source == source

    with pytest.raises(ValueError, match="embed_source"):
        Track(id="t", title="Title", artist="Artist", embed_source="bad")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="embed_source"):
        Track(id="t", title="Title", artist="Artist", embed_source=123)  # type: ignore[arg-type]

    emb = EmbeddingVector((0.1, 0.2))
    upgraded = bare.with_embedding(emb, embed_source="local_core")
    assert upgraded.embedding == emb
    assert upgraded.is_embedded is True
    assert upgraded.embed_source == "local_core"

    preserved = upgraded.with_embedding(EmbeddingVector((0.3, 0.4)))
    assert preserved.embed_source == "local_core"

    with pytest.raises(ValueError, match="embed_source"):
        bare.with_embedding(emb, embed_source="invalid")  # type: ignore[arg-type]


def test_liked_track_entity_validation() -> None:
    liked = LikedTrack(track_id="  itunes:123  ", created_at="2026-12-19T12:00:00Z")
    assert liked.track_id == "itunes:123"
    assert liked.created_at == "2026-12-19T12:00:00Z"
    assert LikedTrack(track_id="local:abc").created_at is None

    with pytest.raises(ValueError, match="track_id"):
        LikedTrack(track_id="   ")
    with pytest.raises(dataclasses.FrozenInstanceError):
        liked.track_id = "other"  # type: ignore[misc]


def test_catalog_analytics_validates_upgrade_and_liked_counts() -> None:
    from domain.entities.analytics import CatalogAnalytics

    stats = CatalogAnalytics(
        total_tracks=10,
        total_embedded=8,
        total_artists=3,
        total_local=2,
        total_itunes=8,
        genres=(),
        bpm_buckets=(),
        sources=(),
        top_keys=(),
    )
    assert stats.local_upgrade_pending_count == 0
    assert stats.liked_tracks_count == 0

    populated = CatalogAnalytics(
        total_tracks=10,
        total_embedded=8,
        total_artists=3,
        total_local=2,
        total_itunes=8,
        genres=(),
        bpm_buckets=(),
        sources=(),
        top_keys=(),
        local_upgrade_pending_count=2,
        liked_tracks_count=5,
    )
    assert populated.local_upgrade_pending_count == 2
    assert populated.liked_tracks_count == 5

    with pytest.raises(ValueError, match="local_upgrade_pending_count"):
        CatalogAnalytics(
            total_tracks=1,
            total_embedded=1,
            total_artists=1,
            total_local=0,
            total_itunes=1,
            genres=(),
            bpm_buckets=(),
            sources=(),
            top_keys=(),
            local_upgrade_pending_count=-1,
        )
    with pytest.raises(ValueError, match="liked_tracks_count"):
        CatalogAnalytics(
            total_tracks=1,
            total_embedded=1,
            total_artists=1,
            total_local=0,
            total_itunes=1,
            genres=(),
            bpm_buckets=(),
            sources=(),
            top_keys=(),
            liked_tracks_count=-1,
        )


def test_index_queue_entities_extended_fields_and_validation() -> None:
    from domain.entities import (
        IndexQueueArtistItem,
        IndexQueueArtistTracksResult,
        IndexQueuePreviewResult,
    )

    item = IndexQueueArtistItem(
        artist="Solomun",
        track_count=2,
        is_liked=True,
        catalog_track_count=5,
        embedded_track_count=3,
        local_track_count=1,
    )
    assert item.catalog_track_count == 5
    assert item.embedded_track_count == 3
    assert item.local_track_count == 1

    default_item = IndexQueueArtistItem(artist="Solomun", track_count=2)
    assert default_item.catalog_track_count == 0
    assert default_item.embedded_track_count == 0
    assert default_item.local_track_count == 0

    for field in ("catalog_track_count", "embedded_track_count", "local_track_count"):
        with pytest.raises(ValueError, match=field):
            IndexQueueArtistItem(artist="Solomun", track_count=2, **{field: -1})  # type: ignore[arg-type]

    default_preview = IndexQueuePreviewResult(total_tracks=10, total_artists=4, artists=(item,))
    assert default_preview.matched_artists == 4

    filtered_preview = IndexQueuePreviewResult(
        total_tracks=10,
        total_artists=4,
        artists=(item,),
        matched_artists=1,
    )
    assert filtered_preview.matched_artists == 1

    with pytest.raises(ValueError, match="matched_artists"):
        IndexQueuePreviewResult(
            total_tracks=10,
            total_artists=4,
            artists=(),
            matched_artists=-1,
        )

    track = Track(id="t1", title="Eternity", artist="Solomun")
    tracks_res = IndexQueueArtistTracksResult(
        artist="Solomun",
        total=2,
        tracks=[track],  # type: ignore[arg-type]
        catalog_track_count=5,
        embedded_track_count=3,
        local_track_count=1,
        is_liked=True,
    )
    assert tracks_res.tracks == (track,)
    assert isinstance(tracks_res.tracks, tuple)
    assert tracks_res.total == 2
    assert tracks_res.catalog_track_count == 5
    assert tracks_res.embedded_track_count == 3
    assert tracks_res.local_track_count == 1
    assert tracks_res.is_liked is True

    with pytest.raises(dataclasses.FrozenInstanceError):
        tracks_res.total = 99  # type: ignore[misc]
    with pytest.raises(ValueError, match="artist"):
        IndexQueueArtistTracksResult(artist="   ", total=0)
    for field in (
        "total",
        "catalog_track_count",
        "embedded_track_count",
        "local_track_count",
    ):
        kwargs: dict[str, object] = {"artist": "Solomun", "total": 0}
        kwargs[field] = -1
        with pytest.raises(ValueError, match=field):
            IndexQueueArtistTracksResult(**kwargs)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="is_liked"):
        IndexQueueArtistTracksResult(artist="Solomun", total=0, is_liked="yes")  # type: ignore[arg-type]


def test_track_maest_fields_validation_and_defaults() -> None:
    bare = Track(id="t", title="Title", artist="Artist")
    assert bare.maest_embedded is False
    assert bare.style_tags == ()

    populated = Track(
        id="t",
        title="Title",
        artist="Artist",
        maest_embedded=True,
        style_tags=["Electronic---Techno", "Electronic---Minimal"],  # type: ignore[arg-type]
    )
    assert populated.maest_embedded is True
    assert populated.style_tags == ("Electronic---Techno", "Electronic---Minimal")
    assert isinstance(populated.style_tags, tuple)

    with pytest.raises(TypeError, match="maest_embedded"):
        Track(id="t", title="Title", artist="Artist", maest_embedded=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="style_tags"):
        Track(id="t", title="Title", artist="Artist", style_tags="Techno")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="style_tags"):
        Track(id="t", title="Title", artist="Artist", style_tags=("Techno", 123))  # type: ignore[arg-type]


def test_catalog_analytics_maest_counts_validation_and_defaults() -> None:
    from domain.entities.analytics import CatalogAnalytics

    bare = CatalogAnalytics(
        total_tracks=10,
        total_embedded=8,
        total_artists=3,
        total_local=2,
        total_itunes=8,
        genres=(),
        bpm_buckets=(),
        sources=(),
        top_keys=(),
    )
    assert bare.maest_embedded_count == 0
    assert bare.maest_pending_count == 0

    populated = CatalogAnalytics(
        total_tracks=10,
        total_embedded=8,
        total_artists=3,
        total_local=2,
        total_itunes=8,
        genres=(),
        bpm_buckets=(),
        sources=(),
        top_keys=(),
        maest_embedded_count=6,
        maest_pending_count=4,
    )
    assert populated.maest_embedded_count == 6
    assert populated.maest_pending_count == 4

    for field in ("maest_embedded_count", "maest_pending_count"):
        with pytest.raises(ValueError, match=field):
            CatalogAnalytics(
                total_tracks=1,
                total_embedded=1,
                total_artists=1,
                total_local=0,
                total_itunes=1,
                genres=(),
                bpm_buckets=(),
                sources=(),
                top_keys=(),
                **{field: -1},
            )
        with pytest.raises(TypeError, match=field):
            CatalogAnalytics(
                total_tracks=1,
                total_embedded=1,
                total_artists=1,
                total_local=0,
                total_itunes=1,
                genres=(),
                bpm_buckets=(),
                sources=(),
                top_keys=(),
                **{field: True},  # type: ignore[arg-type]
            )


def test_related_artist_candidate_provider_sources() -> None:
    from domain.entities import RelatedArtistCandidate

    bare = RelatedArtistCandidate(artist="Adriatique", priority_score=0.9)
    assert bare.provider_sources == ()

    multi = RelatedArtistCandidate(
        artist="Adriatique",
        priority_score=0.9,
        provider_sources=["deezer", "lastfm"],  # type: ignore[arg-type]
    )
    assert multi.provider_sources == ("deezer", "lastfm")
    assert isinstance(multi.provider_sources, tuple)

    with pytest.raises(TypeError, match="provider_sources"):
        RelatedArtistCandidate(
            artist="Adriatique",
            priority_score=0.9,
            provider_sources="deezer",  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError, match="provider_sources"):
        RelatedArtistCandidate(
            artist="Adriatique",
            priority_score=0.9,
            provider_sources=("deezer", 1),  # type: ignore[arg-type]
        )


def test_track_muq_fields_validation_and_is_embedded_derivation() -> None:
    bare = Track(id="t", title="Title", artist="Artist")
    assert bare.muq_mulan_embedded is False
    assert bare.muq_large_embedded is False
    assert bare.muq_embed_source is None
    assert bare.is_embedded is False

    maest_only = Track(id="t", title="Title", artist="Artist", maest_embedded=True)
    assert maest_only.is_embedded is True

    mulan_only = Track(
        id="t",
        title="Title",
        artist="Artist",
        muq_mulan_embedded=True,
        muq_embed_source="local_core",
    )
    assert mulan_only.is_embedded is True
    assert mulan_only.muq_embed_source == "local_core"

    large_only = Track(
        id="t",
        title="Title",
        artist="Artist",
        muq_large_embedded=True,
        muq_embed_source="preview",
    )
    assert large_only.is_embedded is True
    assert large_only.muq_embed_source == "preview"

    for src in ("preview", "local_core", "local_segment"):
        assert (
            Track(id="t", title="Title", artist="Artist", muq_embed_source=src).muq_embed_source
            == src
        )

    with pytest.raises(TypeError, match="muq_mulan_embedded"):
        Track(id="t", title="Title", artist="Artist", muq_mulan_embedded=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="muq_large_embedded"):
        Track(id="t", title="Title", artist="Artist", muq_large_embedded="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="muq_embed_source"):
        Track(id="t", title="Title", artist="Artist", muq_embed_source="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="muq_embed_source"):
        Track(id="t", title="Title", artist="Artist", muq_embed_source=123)  # type: ignore[arg-type]


def test_dj_set_embedding_model_default_and_validation() -> None:
    from domain.entities.dj_set import DJSet

    default_set = DJSet(id="set-1", title="Live Set")
    assert default_set.embedding_model == "muq_mulan"

    legacy_set = DJSet(id="set-2", title="Old Set", embedding_model="clap")
    assert legacy_set.embedding_model == "clap"

    with pytest.raises(ValueError, match="embedding_model"):
        DJSet(id="set-3", title="Bad", embedding_model="maest")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="embedding_model"):
        DJSet(id="set-4", title="Bad", embedding_model=42)  # type: ignore[arg-type]


def test_search_filter_style_filter_validation_and_matching() -> None:
    from domain.entities.search import SearchFilter

    sf = SearchFilter(style_filter="  Electronic---Deep House  ")
    assert sf.style_filter == "Electronic---Deep House"

    with pytest.raises(ValueError, match="style_filter"):
        SearchFilter(style_filter="   ")
    with pytest.raises(TypeError, match="style_filter"):
        SearchFilter(style_filter=123)  # type: ignore[arg-type]

    match_track = Track(
        id="t1",
        title="One",
        artist="A",
        style_tags=("Electronic---Techno", "electronic---deep house"),
    )
    miss_track = Track(
        id="t2",
        title="Two",
        artist="B",
        style_tags=("Electronic---Minimal",),
    )
    no_styles = Track(id="t3", title="Three", artist="C")

    assert sf.matches(match_track) is True
    assert sf.matches(miss_track) is False
    assert sf.matches(no_styles) is False
    assert SearchFilter().matches(no_styles) is True


def test_style_stat_and_catalog_analytics_muq_fields() -> None:
    from domain.entities import CatalogAnalytics, StyleStat

    stat = StyleStat(style="  Electronic---Techno  ", track_count=42)
    assert stat.style == "Electronic---Techno"
    assert stat.track_count == 42

    with pytest.raises(ValueError, match="style"):
        StyleStat(style="   ", track_count=1)
    with pytest.raises(ValueError, match="track_count"):
        StyleStat(style="Techno", track_count=-1)
    with pytest.raises(TypeError, match="track_count"):
        StyleStat(style="Techno", track_count=True)  # type: ignore[arg-type]

    bare = CatalogAnalytics(
        total_tracks=10,
        total_embedded=8,
        total_artists=3,
        total_local=2,
        total_itunes=8,
        genres=(),
        bpm_buckets=(),
        sources=(),
        top_keys=(),
    )
    assert bare.styles == ()
    assert bare.muq_mulan_embedded_count == 0
    assert bare.muq_large_embedded_count == 0
    assert bare.muq_pending_count == 0

    populated = CatalogAnalytics(
        total_tracks=10,
        total_embedded=8,
        total_artists=3,
        total_local=2,
        total_itunes=8,
        genres=(),
        bpm_buckets=(),
        sources=(),
        top_keys=(),
        styles=[stat],  # type: ignore[arg-type]
        muq_mulan_embedded_count=7,
        muq_large_embedded_count=6,
        muq_pending_count=3,
    )
    assert populated.styles == (stat,)
    assert isinstance(populated.styles, tuple)
    assert populated.muq_mulan_embedded_count == 7
    assert populated.muq_large_embedded_count == 6
    assert populated.muq_pending_count == 3

    with pytest.raises(TypeError, match="styles"):
        CatalogAnalytics(
            total_tracks=1,
            total_embedded=1,
            total_artists=1,
            total_local=0,
            total_itunes=1,
            genres=(),
            bpm_buckets=(),
            sources=(),
            top_keys=(),
            styles=("Techno",),  # type: ignore[arg-type]
        )
    for field in (
        "muq_mulan_embedded_count",
        "muq_large_embedded_count",
        "muq_pending_count",
    ):
        with pytest.raises(ValueError, match=field):
            CatalogAnalytics(
                total_tracks=1,
                total_embedded=1,
                total_artists=1,
                total_local=0,
                total_itunes=1,
                genres=(),
                bpm_buckets=(),
                sources=(),
                top_keys=(),
                **{field: -1},
            )
        with pytest.raises(TypeError, match=field):
            CatalogAnalytics(
                total_tracks=1,
                total_embedded=1,
                total_artists=1,
                total_local=0,
                total_itunes=1,
                genres=(),
                bpm_buckets=(),
                sources=(),
                top_keys=(),
                **{field: False},  # type: ignore[arg-type]
            )




