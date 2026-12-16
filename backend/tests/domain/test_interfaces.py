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

