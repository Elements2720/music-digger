"""Local ML adapters: FFmpeg decoding, librosa analysis, OpenMuQ and MAEST embeddings."""

from .ffmpeg_decoder import FFmpegAudioDecoder
from .hardware_probe import HardwareProbe
from .librosa_analyzer import LibrosaFeatureExtractor, analyze_pcm, fold_tempo
from .maest_embedder import MaestAudioEmbedder
from .muq_large_embedder import MuqLargeAudioEmbedder
from .muq_mulan_embedder import MuqMulanAudioEmbedder

__all__ = [
    "FFmpegAudioDecoder",
    "HardwareProbe",
    "LibrosaFeatureExtractor",
    "MaestAudioEmbedder",
    "MuqLargeAudioEmbedder",
    "MuqMulanAudioEmbedder",
    "analyze_pcm",
    "fold_tempo",
]
