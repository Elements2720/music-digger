"""Abstract ports implemented by the data layer."""

from .audio_engine import (
    IAudioDecoder,
    IAudioEmbedder,
    IAudioSegmenter,
    IFeatureExtractor,
    IFingerprinter,
    ISetDownloader,
    IStyleEmbedder,
    StyleEmbeddingResult,
)
from .catalog import ICatalogProvider, ISeedCrawler, ISeedDiscovery
from .downloader import ITrackDownloader, TrackDownloadResult
from .hardware import IHardwareProbe
from .llm import ILLMService
from .local_library import (
    ALLOWED_ARTWORK_MEDIA_TYPES,
    EmbeddedArtwork,
    ILocalArtworkReader,
    ILocalLibraryScanner,
)
from .ml_algorithms import ISequenceOptimizer, ITracklistAligner
from .repositories import (
    IArtistMbidCacheRepository,
    IBlacklistRepository,
    ILikedArtistRepository,
    ILikedTrackRepository,
    IPlannedSetRepository,
    ISeedRepository,
    ISetRepository,
    ITrackAnalyticsStore,
    ITrackCleanupStore,
    ITrackReadStore,
    ITrackRepository,
    ITrackWriteStore,
    MaestTrackEmbedding,
    MuqTrackEmbedding,
    TrackFeatureRepairResult,
)

__all__ = [
    "ALLOWED_ARTWORK_MEDIA_TYPES",
    "EmbeddedArtwork",
    "IArtistMbidCacheRepository",
    "IAudioDecoder",
    "IAudioEmbedder",
    "IAudioSegmenter",
    "IBlacklistRepository",
    "ICatalogProvider",
    "IFeatureExtractor",
    "IFingerprinter",
    "IHardwareProbe",
    "ILLMService",
    "ILikedArtistRepository",
    "ILikedTrackRepository",
    "ILocalArtworkReader",
    "ILocalLibraryScanner",
    "IPlannedSetRepository",
    "ISeedCrawler",
    "ISeedDiscovery",
    "ISeedRepository",
    "ISequenceOptimizer",
    "ISetDownloader",
    "ISetRepository",
    "IStyleEmbedder",
    "ITrackAnalyticsStore",
    "ITrackCleanupStore",
    "ITrackDownloader",
    "ITrackReadStore",
    "ITrackRepository",
    "ITrackWriteStore",
    "ITracklistAligner",
    "MaestTrackEmbedding",
    "MuqTrackEmbedding",
    "StyleEmbeddingResult",
    "TrackDownloadResult",
    "TrackFeatureRepairResult",
]
