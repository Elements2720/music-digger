from __future__ import annotations

import inspect
from abc import ABC

import pytest

from domain.interfaces import (
    IAudioDecoder,
    IAudioEmbedder,
    IAudioSegmenter,
    ICatalogProvider,
    IFeatureExtractor,
    IFingerprinter,
    IHardwareProbe,
    ILLMService,
    ISeedCrawler,
    ISeedDiscovery,
    ISeedRepository,
    ISetDownloader,
    ISetRepository,
    ITrackRepository,
)

ALL_INTERFACES = [
    IAudioDecoder,
    IAudioEmbedder,
    IAudioSegmenter,
    ICatalogProvider,
    IFeatureExtractor,
    IFingerprinter,
    IHardwareProbe,
    ILLMService,
    ISeedCrawler,
    ISeedDiscovery,
    ISeedRepository,
    ISetDownloader,
    ISetRepository,
    ITrackRepository,
]


@pytest.mark.parametrize("interface", ALL_INTERFACES, ids=lambda cls: cls.__name__)
def test_interface_is_an_abstract_base_class(interface: type[ABC]) -> None:
    assert issubclass(interface, ABC)
    assert inspect.isabstract(interface)
    assert interface.__abstractmethods__
    with pytest.raises(TypeError):
        interface()  # type: ignore[abstract]


def test_llm_interface_exposes_the_required_operations() -> None:
    assert {
        "extract_tracklist_from_comments",
        "generate_seed_artists",
        "tag_track_vibe",
    } <= ILLMService.__abstractmethods__


def test_seed_discovery_interface_exposes_discover() -> None:
    assert {"discover"} <= ISeedDiscovery.__abstractmethods__


def test_repository_interfaces_expose_expected_operations() -> None:
    assert {
        "upsert_many",
        "get_by_id",
        "get_by_external_id",
        "find_similar",
        "find_by_filter",
        "search_tracks",
        "mark_heard",
        "set_heard",
        "get_heard_ids",
        "count",
    } <= ITrackRepository.__abstractmethods__
    assert {
        "save",
        "get_by_id",
        "list_all",
        "delete",
        "count",
        "find_similar_sets",
    } <= ISetRepository.__abstractmethods__
    assert {
        "upsert_many",
        "get_by_name",
        "list_by_status",
        "update_status",
        "count_by_category",
    } <= ISeedRepository.__abstractmethods__


def test_audio_interfaces_expose_expected_operations() -> None:
    assert {
        "decode",
        "decode_url",
        "decode_segment",
    } <= IAudioDecoder.__abstractmethods__
    assert {"extract"} <= IFeatureExtractor.__abstractmethods__
    assert {"embed", "embed_batch"} <= IAudioEmbedder.__abstractmethods__
    assert {"plan_segments", "detect_passages"} <= IAudioSegmenter.__abstractmethods__
    assert {"compute", "identify"} <= IFingerprinter.__abstractmethods__
    assert {"download", "fetch_set"} <= ISetDownloader.__abstractmethods__
    assert {"probe"} <= IHardwareProbe.__abstractmethods__
    assert {"search_tracks", "lookup_track", "list_artist_tracks", "fetch_preview"} <= (
        ICatalogProvider.__abstractmethods__
    )
    assert {"crawl"} <= ISeedCrawler.__abstractmethods__


def test_embed_text_is_optional_with_a_sane_default() -> None:
    assert "embed_text" not in IAudioEmbedder.__abstractmethods__


def test_identify_async_is_optional_with_a_working_default() -> None:
    """Sync fingerprinters get a thread-based async default for free."""

    from domain.entities.track import AudioBuffer, Track
    from domain.interfaces.audio_engine import IFingerprinter

    class SyncOnlyFingerprinter(IFingerprinter):
        def compute(self, audio: AudioBuffer) -> str:  # pragma: no cover
            return "fingerprint"

        def identify(self, audio: AudioBuffer) -> Track | None:
            return Track(id="itunes:1", title="Song", artist="Artist")

    import asyncio

    audio = AudioBuffer(pcm_bytes=b"\x00\x00\x00\x00", sample_rate=8000)
    reference = asyncio.run(SyncOnlyFingerprinter().identify_async(audio))
    assert reference is not None
    assert reference.display_name == "Artist - Song"


def test_repository_interfaces_expose_phase3_operations() -> None:
    assert {
        "list_unembedded",
        "list_embedded",
        "mark_index_failed",
        "list_reindexable",
        "reset_embeddings",
    } <= ITrackRepository.__abstractmethods__


def test_track_repository_exposes_phase1_default_contracts() -> None:
    import inspect

    for method in (
        "get_track_taste_ranking",
        "find_taste_matches",
        "get_artist_taste_scores_for_artists",
        "get_top_genres",
        "get_cached_catalog_analytics",
        "get_heard_ids_for",
        "count_heard",
        "ensure_vector_index",
        "get_metadata_by_id",
        "set_local_path",
    ):
        assert hasattr(ITrackRepository, method)
        assert method not in ITrackRepository.__abstractmethods__

    sig_artists = inspect.signature(ITrackRepository.list_artists_summary)
    assert "include_taste" in sig_artists.parameters
    assert "include_artwork" in sig_artists.parameters
    assert sig_artists.parameters["include_taste"].default is True
    assert sig_artists.parameters["include_artwork"].default is True

    sig_by_names = inspect.signature(ITrackRepository.list_artists_summary_by_names)
    assert "min_year" in sig_by_names.parameters
    assert "include_artwork" in sig_by_names.parameters

    assert hasattr(ISeedRepository, "get_dashboard_counts")


def test_track_repository_inherits_segregated_parent_abcs() -> None:
    from domain.interfaces import (
        ITrackAnalyticsStore,
        ITrackCleanupStore,
        ITrackReadStore,
        ITrackRepository,
        ITrackWriteStore,
    )

    assert issubclass(ITrackRepository, ITrackReadStore)
    assert issubclass(ITrackRepository, ITrackWriteStore)
    assert issubclass(ITrackRepository, ITrackAnalyticsStore)
    assert issubclass(ITrackRepository, ITrackCleanupStore)
    # Every segregated role ABC must own at least one domain contract method.
    assert "get_by_id" in ITrackReadStore.__abstractmethods__
    assert "upsert_many" in ITrackWriteStore.__abstractmethods__
    assert hasattr(ITrackAnalyticsStore, "find_taste_matches")
    assert hasattr(ITrackCleanupStore, "delete_by_artists")
    assert "get_dashboard_counts" not in ISeedRepository.__abstractmethods__


def test_wave_1b_algorithmic_abcs_and_non_abstract_repository_defaults() -> None:
    import asyncio

    from domain.entities import IndexQueuePreviewResult, MalformedSeedsPurgeResult
    from domain.entities.track import Track
    from domain.interfaces import (
        ISequenceOptimizer,
        ITrackAnalyticsStore,
        ITracklistAligner,
    )

    assert issubclass(ISequenceOptimizer, ABC)
    assert "optimize" in ISequenceOptimizer.__abstractmethods__
    assert issubclass(ITracklistAligner, ABC)
    assert "align" in ITracklistAligner.__abstractmethods__
    assert hasattr(ITracklistAligner, "are_same_track")

    assert "list_related_artists" not in ISeedDiscovery.__abstractmethods__
    assert hasattr(ISeedDiscovery, "list_related_artists")

    sig_summary = inspect.signature(ITrackAnalyticsStore.list_artists_summary)
    for param in ("genres", "genre_mode", "max_year", "include_unknown_year"):
        assert param in sig_summary.parameters

    for fn in (
        ITrackAnalyticsStore.get_track_taste_ranking,
        ITrackAnalyticsStore.find_taste_matches,
    ):
        sig = inspect.signature(fn)
        assert sig.parameters["exclude_liked_artists"].default is False
        assert sig.parameters["diversity"].default == 0.0

    for non_abs in (
        "find_similar_artists_by_seed_keys",
        "preview_index_queue",
        "resolve_canonical_ids",
        "resolve_index_candidate_ids",
    ):
        assert hasattr(ITrackRepository, non_abs)
        assert non_abs not in ITrackRepository.__abstractmethods__

    assert "purge_malformed_seeds_report" not in ISeedRepository.__abstractmethods__

    class DummyAnalytics(ITrackAnalyticsStore):
        async def get_track_taste_ranking(self, **kwargs):  # type: ignore[override]
            # Deliberately non-descending insertion order to prove MMR diversity order is kept
            return {"mmr-1": 82.0, "mmr-2": 95.0, "mmr-3": 88.0}

    analytics = DummyAnalytics()
    assert asyncio.run(
        analytics.find_similar_artists_by_seed_keys(frozenset({"solomun"}))
    ) == (0, ())
    assert asyncio.run(analytics.preview_index_queue()) == IndexQueuePreviewResult(
        0, 0, ()
    )
    mmr_matches = asyncio.run(analytics.find_taste_matches(diversity=0.15, limit=2))
    assert mmr_matches == (("mmr-1", 82.0), ("mmr-2", 95.0))
    std_matches = asyncio.run(analytics.find_taste_matches(diversity=0.0, limit=2))
    assert std_matches == (("mmr-2", 95.0), ("mmr-3", 88.0))

    class DummySeedRepo(ISeedRepository):
        async def upsert_many(self, seeds):
            return 0

        async def record_discovery(self, seeds, *, priority_increment=0.05):
            return 0

        async def get_by_name(self, name):
            return None

        async def list_by_status(self, status, limit=100, **kwargs):
            return ()

        async def update_status(self, name, status):
            return None

        async def count_by_category(self, category):
            return 0

        async def count_by_status(self, status):
            return 0

        async def count(self):
            return 0

    assert asyncio.run(
        DummySeedRepo().purge_malformed_seeds_report()
    ) == MalformedSeedsPurgeResult(0, 0, ())
    _ = Track


def test_pipeline_fix_domain_contracts_and_defaults() -> None:
    import asyncio

    from domain.entities import (
        ArtistLivePreviewResult,
        SeedBreakdown,
        SeedSourceStat,
        SeedWriteSummary,
    )
    from domain.errors import AudioDecodeError, AudioFileMissingError
    from domain.interfaces import ITrackReadStore, ITrackWriteStore

    assert issubclass(AudioFileMissingError, AudioDecodeError)

    summary = SeedWriteSummary(inserted_pending=3, updated_existing=2)
    assert summary.inserted_pending == 3
    assert summary.updated_existing == 2
    assert summary.skipped_blacklisted == 0
    with pytest.raises(ValueError, match="inserted_pending"):
        SeedWriteSummary(inserted_pending=-1, updated_existing=0)
    with pytest.raises(ValueError, match="updated_existing"):
        SeedWriteSummary(inserted_pending=0, updated_existing=-1)
    with pytest.raises(ValueError, match="skipped_blacklisted"):
        SeedWriteSummary(inserted_pending=0, updated_existing=0, skipped_blacklisted=-1)
    with pytest.raises(TypeError, match="inserted_pending"):
        SeedWriteSummary(inserted_pending=True, updated_existing=0)  # type: ignore[arg-type]

    stat = SeedSourceStat(source="itunes-crawl", total=10, pending=4, fetched=5, failed=1)
    assert stat.trusted is False
    trusted_stat = SeedSourceStat(
        source="user", total=1, pending=1, fetched=0, failed=0, trusted=True
    )
    assert trusted_stat.trusted is True
    with pytest.raises(TypeError, match="trusted"):
        SeedSourceStat(
            source="user", total=1, pending=1, fetched=0, failed=0, trusted="yes"  # type: ignore[arg-type]
        )

    breakdown = SeedBreakdown(total=5, pending=2, fetched=2, failed=1, by_source=(stat,))
    assert breakdown.trusted_pending == 0
    assert breakdown.untrusted_pending == 0
    assert breakdown.review_only == 0
    assert breakdown.filtered_empty == 0
    for field_name in (
        "trusted_pending",
        "untrusted_pending",
        "review_only",
        "filtered_empty",
    ):
        with pytest.raises(ValueError, match=field_name):
            SeedBreakdown(
                total=0, pending=0, fetched=0, failed=0, by_source=(), **{field_name: -1}
            )

    preview = ArtistLivePreviewResult(artist="Solomun")
    assert preview.seed_source is None
    assert preview.is_trusted is True
    preview_untrusted = ArtistLivePreviewResult(
        artist="Unknown DJ", seed_source="itunes-snowball", is_trusted=False
    )
    assert preview_untrusted.seed_source == "itunes-snowball"
    assert preview_untrusted.is_trusted is False
    with pytest.raises(TypeError, match="is_trusted"):
        ArtistLivePreviewResult(artist="Solomun", is_trusted=1)  # type: ignore[arg-type]

    sig_discover = inspect.signature(ISeedDiscovery.discover)
    assert "exclude_artists" in sig_discover.parameters
    assert sig_discover.parameters["exclude_artists"].default == ()

    sig_list = inspect.signature(ISeedRepository.list_by_status)
    assert "exclude_blacklisted" in sig_list.parameters
    assert sig_list.parameters["exclude_blacklisted"].default is False

    for method in ("record_discovery_detailed", "list_known_artist_keys", "promote_seeds"):
        assert hasattr(ISeedRepository, method)
        assert method not in ISeedRepository.__abstractmethods__
    assert "clear_local_path" not in ITrackWriteStore.__abstractmethods__
    assert "resolve_local_only_index_ids" not in ITrackReadStore.__abstractmethods__

    class DummySeedRepo(ISeedRepository):
        async def upsert_many(self, seeds):
            return 0

        async def record_discovery(self, seeds, *, priority_increment=0.05):
            return 4

        async def get_by_name(self, name):
            return None

        async def list_by_status(self, status, limit=100, **kwargs):
            return ()

        async def update_status(self, name, status):
            return None

        async def count_by_category(self, category):
            return 0

        async def count_by_status(self, status):
            return 0

        async def count(self):
            return 0

    class DummyReadStore(ITrackReadStore):
        async def get_by_id(self, track_id):
            return None

        async def get_by_external_id(self, source, external_id):
            return None

        async def get_many(self, track_ids):
            return ()

        async def find_similar(self, embedding, search_filter):
            return ()

        async def find_by_filter(self, search_filter):
            return ()

        async def search_tracks(self, query, limit=30):
            return ()

        async def get_heard_ids(self):
            return frozenset()

        async def count(self):
            return 0

        async def count_embedded(self):
            return 0

        async def list_unembedded(self, limit=100, *, max_failures=3):
            return ()

        async def list_embedded(self, limit=20, *, offset=0, features_first=False):
            return ()

        async def list_reindexable(self, limit=100, *, max_failures=3):
            return ()

    class DummyWriteStore(ITrackWriteStore):
        async def upsert_many(self, tracks):
            return 0

        async def mark_heard(self, track_id):
            return None

        async def set_heard(self, track_id, heard):
            return None

        async def mark_index_failed(self, track_id):
            return None

        async def reset_embeddings(self):
            return 0

    seed_repo = DummySeedRepo()
    assert asyncio.run(seed_repo.record_discovery_detailed(())) == SeedWriteSummary(
        inserted_pending=4, updated_existing=0, skipped_blacklisted=0
    )
    assert asyncio.run(seed_repo.list_known_artist_keys()) == frozenset()
    assert asyncio.run(seed_repo.promote_seeds(("Solomun",))) == 0
    assert asyncio.run(DummyReadStore().resolve_local_only_index_ids()) == ()
    assert asyncio.run(DummyWriteStore().clear_local_path("track:1")) is False


def test_maest_and_online_discovery_domain_contracts() -> None:
    import asyncio
    import dataclasses

    from domain.entities import RelatedArtistCandidate, SeedArtist
    from domain.interfaces import (
        IArtistMbidCacheRepository,
        IStyleEmbedder,
        MaestTrackEmbedding,
        StyleEmbeddingResult,
    )
    from domain.interfaces.repositories import (
        IColabWorkTracker,
        ITrackAnalyticsStore,
        ITrackReadStore,
        ITrackWriteStore,
    )
    from domain.value_objects.audio_features import EmbeddingVector

    vec = EmbeddingVector((0.2, 0.4, 0.6))

    # StyleEmbeddingResult validation
    style_res = StyleEmbeddingResult(
        vector=vec,
        style_tags=["Electronic---Techno"],  # type: ignore[arg-type]
    )
    assert style_res.vector == vec
    assert style_res.style_tags == ("Electronic---Techno",)
    with pytest.raises(dataclasses.FrozenInstanceError):
        style_res.style_tags = ()  # type: ignore[misc]
    with pytest.raises(TypeError, match="vector"):
        StyleEmbeddingResult(vector=(0.1, 0.2), style_tags=())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="style_tags"):
        StyleEmbeddingResult(vector=vec, style_tags="Techno")  # type: ignore[arg-type]

    # IStyleEmbedder ABC
    assert issubclass(IStyleEmbedder, ABC)
    assert {
        "model_id",
        "embedding_dimension",
        "embed_batch_with_styles",
    } <= IStyleEmbedder.__abstractmethods__
    with pytest.raises(TypeError):
        IStyleEmbedder()  # type: ignore[abstract]

    # MaestTrackEmbedding validation
    item = MaestTrackEmbedding(
        track_id="  itunes:42  ",
        vector=vec,
        style_tags=["Electronic---House"],  # type: ignore[arg-type]
        bpm=126.0,
        camelot_key=" 8A ",
        genre=" House ",
    )
    assert item.track_id == "itunes:42"
    assert item.vector == vec
    assert item.style_tags == ("Electronic---House",)
    assert item.bpm == 126.0
    assert item.camelot_key == "8A"
    assert item.genre == "House"
    with pytest.raises(ValueError, match="track_id"):
        MaestTrackEmbedding(track_id="  ", vector=vec)
    with pytest.raises(TypeError, match="vector"):
        MaestTrackEmbedding(track_id="t1", vector=(0.1, 0.2))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="style_tags"):
        MaestTrackEmbedding(track_id="t1", vector=vec, style_tags="House")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="bpm"):
        MaestTrackEmbedding(track_id="t1", vector=vec, bpm=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="camelot_key"):
        MaestTrackEmbedding(track_id="t1", vector=vec, camelot_key="  ")
    with pytest.raises(ValueError, match="genre"):
        MaestTrackEmbedding(track_id="t1", vector=vec, genre="  ")

    # IArtistMbidCacheRepository ABC
    assert issubclass(IArtistMbidCacheRepository, ABC)
    assert {"get", "put"} <= IArtistMbidCacheRepository.__abstractmethods__
    with pytest.raises(TypeError):
        IArtistMbidCacheRepository()  # type: ignore[abstract]

    # New default non-abstract methods & signatures
    for method in (
        "get_maest_pending_ids",
        "get_maest_vector_by_id",
        "count_maest_embedded",
        "count_maest_pending",
        "find_similar_maest",
    ):
        assert hasattr(ITrackReadStore, method)
        assert method not in ITrackReadStore.__abstractmethods__

    assert hasattr(ITrackAnalyticsStore, "resolve_active_taste_model")
    assert "resolve_active_taste_model" not in ITrackAnalyticsStore.__abstractmethods__

    for method in ("upsert_maest_many", "reset_maest_embeddings"):
        assert hasattr(ITrackWriteStore, method)
        assert method not in ITrackWriteStore.__abstractmethods__

    assert "list_related_artists_detailed" not in ISeedDiscovery.__abstractmethods__

    for fn in (
        ITrackAnalyticsStore.preview_index_queue,
        ITrackAnalyticsStore.preview_index_queue_artist_tracks,
    ):
        sig = inspect.signature(fn)
        assert "maest_backfill_only" in sig.parameters
        assert sig.parameters["maest_backfill_only"].default is False

    sig_outstanding = inspect.signature(IColabWorkTracker.list_outstanding_track_ids)
    assert "engines" in sig_outstanding.parameters
    assert sig_outstanding.parameters["engines"].default is None
    assert (
        sig_outstanding.parameters["engines"].kind
        is inspect.Parameter.KEYWORD_ONLY
    )

    sig_llm = inspect.signature(ILLMService.generate_seed_artists)
    assert "reference_artists" in sig_llm.parameters
    assert sig_llm.parameters["reference_artists"].default == ()

    class DummyRead(ITrackReadStore):
        async def get_by_id(self, track_id):
            return None

        async def get_by_external_id(self, source, external_id):
            return None

        async def get_many(self, track_ids):
            return ()

        async def find_similar(self, embedding, search_filter):
            return ()

        async def find_by_filter(self, search_filter):
            return ()

        async def search_tracks(self, query, limit=30):
            return ()

        async def get_heard_ids(self):
            return frozenset()

        async def count(self):
            return 0

        async def count_embedded(self):
            return 0

        async def list_unembedded(self, limit=100, *, max_failures=3):
            return ()

        async def list_embedded(self, limit=20, *, offset=0, features_first=False):
            return ()

        async def list_reindexable(self, limit=100, *, max_failures=3):
            return ()

    class DummyWrite(ITrackWriteStore):
        async def upsert_many(self, tracks):
            return 0

        async def mark_heard(self, track_id):
            return None

        async def set_heard(self, track_id, heard):
            return None

        async def mark_index_failed(self, track_id):
            return None

        async def reset_embeddings(self):
            return 0

    class DummyAnalytics(ITrackAnalyticsStore):
        pass

    class DummyDiscovery(ISeedDiscovery):
        async def discover(self, **kwargs):
            return ()

        async def list_related_artists(self, artist_name, *, limit=10):
            return (
                SeedArtist(
                    name="Stephan Bodzin",
                    priority_score=0.88,
                    category="electronic",
                    source="deezer-graph",
                    external_id="99",
                ),
            )

    from domain.entities.search import SearchFilter

    read = DummyRead()
    write = DummyWrite()
    assert asyncio.run(read.get_maest_pending_ids()) == ()
    assert asyncio.run(read.get_maest_vector_by_id("t1")) is None
    assert asyncio.run(read.count_maest_embedded()) == 0
    assert asyncio.run(read.count_maest_pending()) == 0
    assert asyncio.run(read.find_similar_maest(vec, SearchFilter())) == ()
    assert asyncio.run(DummyAnalytics().resolve_active_taste_model()) == "muq_mulan"
    assert asyncio.run(write.upsert_maest_many((item,))) == 0
    assert asyncio.run(write.reset_maest_embeddings()) == 0
    assert asyncio.run(
        DummyDiscovery().list_related_artists_detailed("Solomun", limit=15)
    ) == (
        RelatedArtistCandidate(
            artist="Stephan Bodzin",
            priority_score=0.88,
            source="deezer-graph",
            external_id="99",
            provider_sources=("deezer-graph",),
        ),
    )


def test_muq_3model_domain_interfaces_and_defaults() -> None:
    import asyncio

    from domain.entities.dj_set import TrackMatch
    from domain.entities.search import SearchFilter
    from domain.entities.track import Track
    from domain.interfaces import (
        IAudioEmbedder,
        IStyleEmbedder,
        MuqTrackEmbedding,
    )
    from domain.interfaces.repositories import (
        ColabExportSummary,
        ITrackAnalyticsStore,
        ITrackReadStore,
        ITrackWriteStore,
    )
    from domain.value_objects.audio_features import EmbeddingVector

    mulan_vec = EmbeddingVector((1.0, 0.0))
    large_vec = EmbeddingVector((0.0, 1.0, 0.0))

    # Optional non-abstract lifecycle hooks on embedder ABCs
    for abc_cls in (IAudioEmbedder, IStyleEmbedder):
        for hook in ("offload_to_cpu", "close"):
            assert hasattr(abc_cls, hook)
            assert hook not in abc_cls.__abstractmethods__

    # MuqTrackEmbedding validation
    bundle = MuqTrackEmbedding(
        track_id="  t1  ",
        mulan_vector=mulan_vec,
        large_vector=large_vec,
        embed_source="local_core",
        bpm=126.0,
        camelot_key=" 8A ",
        genre=" Techno ",
    )
    assert bundle.track_id == "t1"
    assert bundle.embed_source == "local_core"
    assert bundle.camelot_key == "8A"
    assert bundle.genre == "Techno"
    assert MuqTrackEmbedding(track_id="t1", mulan_vector=mulan_vec).embed_source == "preview"
    assert MuqTrackEmbedding(track_id="t1", large_vector=large_vec).mulan_vector is None

    with pytest.raises(ValueError, match="mulan_vector or large_vector"):
        MuqTrackEmbedding(track_id="t1")
    with pytest.raises(TypeError, match="mulan_vector"):
        MuqTrackEmbedding(track_id="t1", mulan_vector=(1.0, 0.0))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="large_vector"):
        MuqTrackEmbedding(track_id="t1", large_vector=(1.0, 0.0))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="embed_source"):
        MuqTrackEmbedding(track_id="t1", mulan_vector=mulan_vec, embed_source="bad")  # type: ignore[arg-type]

    # ColabExportSummary default engine
    summary = ColabExportSummary(
        export_id="exp-1",
        status="active",
        total_selected=10,
        resolved_tracks=0,
        pending_tracks=10,
        error_tracks=0,
        created_at="2026-12-27T00:00:00Z",
        updated_at="2026-12-27T00:00:00Z",
    )
    assert summary.engine == "muq"

    # Abstract find_by_filter remains abstract
    assert "find_by_filter" in ITrackReadStore.__abstractmethods__

    # Verify signatures on analytics store
    sig_artists = inspect.signature(ITrackAnalyticsStore.list_artists_summary)
    assert "style" in sig_artists.parameters
    assert sig_artists.parameters["style"].default is None
    for fn in (
        ITrackAnalyticsStore.get_track_taste_ranking,
        ITrackAnalyticsStore.find_taste_matches,
    ):
        sig = inspect.signature(fn)
        assert "style_filter" in sig.parameters
        assert sig.parameters["style_filter"].default is None
    for fn in (
        ITrackAnalyticsStore.preview_index_queue,
        ITrackAnalyticsStore.preview_index_queue_artist_tracks,
    ):
        sig = inspect.signature(fn)
        assert "muq_backfill_only" in sig.parameters
        assert sig.parameters["muq_backfill_only"].default is False

    sig_reset = inspect.signature(ITrackWriteStore.reset_embeddings)
    assert "engine" in sig_reset.parameters
    assert sig_reset.parameters["engine"].default == "all"

    t_done = Track(
        id="t-done",
        title="Done",
        artist="Art",
        local_path="/music/done.flac",
        maest_embedded=True,
        muq_mulan_embedded=True,
        muq_large_embedded=True,
        muq_embed_source="local_core",
    )
    t_legacy_only = Track(
        id="t-legacy",
        title="Legacy",
        artist="Art",
        local_path="/music/legacy.flac",
        is_embedded=True,
        embed_source="local_core",
        maest_embedded=True,
    )
    t_missing_large = Track(
        id="t-nolarge",
        title="NoLarge",
        artist="Art",
        local_path="/music/nolarge.flac",
        maest_embedded=True,
        muq_mulan_embedded=True,
        muq_embed_source="local_core",
    )
    sentinel_match = TrackMatch(track=t_done, similarity_score=0.9)

    class StubRead(ITrackReadStore):
        def __init__(self) -> None:
            self.find_similar_calls = 0

        async def get_by_id(self, track_id):
            return None

        async def get_by_external_id(self, source, external_id):
            return None

        async def get_many(self, track_ids):
            return (t_done,)

        async def find_similar(self, embedding, search_filter):
            self.find_similar_calls += 1
            return (sentinel_match,)

        async def find_by_filter(self, search_filter):
            return (t_done, t_legacy_only)

        async def search_tracks(self, query, limit=30):
            return ()

        async def get_heard_ids(self):
            return frozenset()

        async def count(self):
            return 3

        async def count_embedded(self):
            return 3

        async def list_unembedded(self, limit=100, *, max_failures=3):
            return ()

        async def list_embedded(self, limit=20, *, offset=0, features_first=False):
            return ()

        async def list_reindexable(self, limit=100, *, max_failures=3):
            return (t_done, t_legacy_only, t_missing_large)

        async def get_embedded_ids(self, track_ids):
            return frozenset({"t-done"})

        async def get_embedded_local_paths(self, paths):
            return frozenset({"/music/done.flac"})

    class StubWrite(ITrackWriteStore):
        async def upsert_many(self, tracks):
            return 0

        async def mark_heard(self, track_id):
            return None

        async def set_heard(self, track_id, heard):
            return None

        async def mark_index_failed(self, track_id):
            return None

        async def reset_embeddings(self, engine="all"):
            return 0

    class StubAnalytics(ITrackAnalyticsStore):
        def __init__(self) -> None:
            self.seen_style_filter: str | None = None

        async def get_track_taste_ranking(self, **kwargs):  # type: ignore[override]
            self.seen_style_filter = kwargs.get("style_filter")
            return {}

    read = StubRead()
    sf = SearchFilter()
    assert asyncio.run(read.find_by_filter_page(sf, offset=0)) == (t_done, t_legacy_only)
    assert asyncio.run(read.find_by_filter_page(sf, offset=2)) == ()
    assert asyncio.run(read.count_by_filter(sf)) == 2
    assert asyncio.run(read.get_fully_embedded_ids(("t-done", "t-legacy"))) == frozenset({"t-done"})
    assert asyncio.run(
        read.get_fully_embedded_local_paths(("/music/done.flac",))
    ) == frozenset({"/music/done.flac"})
    assert asyncio.run(read.get_muq_pending_ids(10)) == ()
    assert asyncio.run(read.count_muq_pending()) == 0
    assert asyncio.run(read.count_muq_mulan_embedded()) == 0
    assert asyncio.run(read.count_muq_large_embedded()) == 0
    assert asyncio.run(read.get_all_models_pending_ids(10)) == ()
    assert asyncio.run(read.count_all_models_pending()) == 0
    assert asyncio.run(read.get_muq_mulan_vector_by_id("t-done")) is None
    assert asyncio.run(read.get_muq_large_vector_by_id("t-done")) is None
    assert asyncio.run(read.get_muq_mulan_vectors_by_ids(("t-done",))) == {}
    assert asyncio.run(read.get_muq_large_vectors_by_ids(("t-done",))) == {}
    assert asyncio.run(read.get_maest_vectors_by_ids(("t-done",))) == {}
    assert asyncio.run(read.get_muq_mulan_domain_means()) is None
    assert asyncio.run(read.get_muq_large_domain_means()) is None
    assert asyncio.run(read.find_similar_muq_mulan(mulan_vec, sf)) == (sentinel_match,)
    assert read.find_similar_calls == 1
    assert asyncio.run(read.find_similar_muq_large(large_vec, sf)) == ()

    # local_upgrade_only skips ONLY when all 3 models + muq_embed_source == 'local_core'
    candidates = asyncio.run(read.resolve_index_candidate_ids(local_upgrade_only=True))
    assert candidates == ("t-legacy", "t-nolarge")

    assert asyncio.run(StubWrite().upsert_muq_many((bundle,))) == 0

    analytics = StubAnalytics()
    assert asyncio.run(analytics.get_top_styles()) == ()
    asyncio.run(analytics.find_taste_matches(style_filter="Electronic---Techno"))
    assert analytics.seen_style_filter == "Electronic---Techno"


