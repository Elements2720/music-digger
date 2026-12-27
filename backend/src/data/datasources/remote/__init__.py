"""Remote catalog and seed-discovery adapters."""

from .artist_parser import parse_collaborators
from .composite_discovery import CompositeSimilarArtistDiscovery
from .deezer_seed_crawler import CORE_ELECTRONIC_ARTISTS, DeezerSeedCrawler
from .itunes_provider import ITunesProvider
from .lastfm_provider import LastFmSimilarProvider
from .listenbrainz_provider import ListenBrainzSimilarProvider
from .rate_limiter import AsyncTokenBucket

__all__ = [
    "CORE_ELECTRONIC_ARTISTS",
    "AsyncTokenBucket",
    "CompositeSimilarArtistDiscovery",
    "DeezerSeedCrawler",
    "ITunesProvider",
    "LastFmSimilarProvider",
    "ListenBrainzSimilarProvider",
    "parse_collaborators",
]
