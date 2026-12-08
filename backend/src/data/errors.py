"""Data-layer exception types (re-exported from domain.errors)."""

from __future__ import annotations

from domain.errors import (
    AudioDecodeError,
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
    ProviderRateLimitError,
    SetDownloadError,
)

__all__ = [
    "AudioDecodeError",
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
    "ProviderRateLimitError",
    "SetDownloadError",
]
