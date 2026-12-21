"""Data-layer exception types (re-exported from domain.errors)."""

from __future__ import annotations

from domain.errors import (
    ArtistBlacklistedError,
    AudioDecodeError,
    AudioFileMissingError,
    AudioPipelineError,
    DataLayerError,
    EmbeddingError,
    FFmpegNotFoundError,
    FingerprintError,
    IndexRunAbortedError,
    LLMError,
    PreviewDownloadError,
    PreviewTransientError,
    ProviderError,
    ProviderNotFoundError,
    ProviderRateLimitError,
    SetDownloadError,
)

__all__ = [
    "ArtistBlacklistedError",
    "AudioDecodeError",
    "AudioFileMissingError",
    "AudioPipelineError",
    "DataLayerError",
    "EmbeddingError",
    "FFmpegNotFoundError",
    "FingerprintError",
    "IndexRunAbortedError",
    "LLMError",
    "PreviewDownloadError",
    "PreviewTransientError",
    "ProviderError",
    "ProviderNotFoundError",
    "ProviderRateLimitError",
    "SetDownloadError",
]
