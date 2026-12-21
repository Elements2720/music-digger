"""Abstract ports implemented by the data layer."""

from .audio_engine import (
    IAudioDecoder,
    IAudioEmbedder,
    IAudioSegmenter,
    IFeatureExtractor,
    IFingerprinter,
    ISetDownloader,
)
from .catalog import ICatalogProvider, ISeedCrawler, ISeedDiscovery
from .downloader import ITrackDownloader, TrackDownloadResult
from .hardware import IHardwareProbe
from .llm import ILLMService
from .local_library import ILocalLibraryScanner
from .ml_algorithms import ISequenceOptimizer, ITracklistAligner
from .repositories import (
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
    TrackFeatureRepairResult,
)

__all__ = [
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
    "ILocalLibraryScanner",
    "IPlannedSetRepository",
    "ISeedCrawler",
    "ISeedDiscovery",
    "ISeedRepository",
    "ISequenceOptimizer",
    "ISetDownloader",
    "ISetRepository",
    "ITrackAnalyticsStore",
    "ITrackCleanupStore",
    "ITrackDownloader",
    "ITrackReadStore",
    "ITrackRepository",
    "ITrackWriteStore",
    "ITracklistAligner",
    "TrackDownloadResult",
    "TrackFeatureRepairResult",
]
