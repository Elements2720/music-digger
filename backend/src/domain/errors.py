"""Shared domain exception types for catalog, audio, and indexing workflows."""

from __future__ import annotations


class DataLayerError(Exception):
    """Base class for adapter failures."""


class ProviderError(DataLayerError):
    """A remote catalog/provider request failed."""


class ProviderNotFoundError(ProviderError):
    """A requested artist, track, or resource was not found on the provider."""


class ProviderRateLimitError(ProviderError):
    """A provider kept returning rate-limit responses after retries."""


class ArtistBlacklistedError(ValueError):
    """Raised when an operation targets an artist currently on the blacklist."""


class LLMError(DataLayerError):
    """The configured local LLM could not produce a usable response."""


class AudioPipelineError(DataLayerError):
    """Base class for audio decode/analysis failures."""


class FFmpegNotFoundError(AudioPipelineError):
    """No usable ``ffmpeg`` binary was found on this machine."""


class PreviewDownloadError(AudioPipelineError):
    """A preview URL could not be downloaded (404, empty, too large, 4xx)."""


class PreviewTransientError(PreviewDownloadError):
    """A preview download failed after retries due to transient network/5xx/429 errors."""


class AudioDecodeError(AudioPipelineError):
    """FFmpeg failed or produced no usable PCM for the given audio payload."""


class AudioFileMissingError(AudioDecodeError):
    """A local audio file referenced by a track no longer exists on disk."""


class EmbeddingError(DataLayerError):
    """The local embedding model could not produce a usable vector."""


class SetDownloadError(DataLayerError):
    """A DJ set could not be resolved or downloaded to disk."""


class FingerprintError(DataLayerError):
    """The audio fingerprint service could not complete a request."""


class IndexRunAbortedError(Exception):
    """Raised when an index run aborts due to an infrastructure outage."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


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
