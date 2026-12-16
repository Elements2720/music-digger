"""Exact-ID fingerprinting through ``shazamio``.

Each passage contributes a ~12 s snippet; recognition runs under a semaphore
(default 3) with small jitter so Shazam's public endpoint is never hammered.
Unreleased IDs, unknown tracks, and network hiccups all degrade gracefully to
``None`` — "no match" must never abort an analysis. ``shazamio`` is imported
lazily inside the recognition path and snippets are wrapped into a 16-bit WAV
container in memory via ``soundfile``.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import random
from collections.abc import Callable
from typing import Any

import numpy as np
import soundfile as sf

from domain.entities.track import AudioBuffer, TrackReference
from domain.interfaces.audio_engine import IFingerprinter

from ...errors import FingerprintError

LOGGER = logging.getLogger(__name__)

#: Parallel recognition ceiling — polite toward the public Shazam endpoint.
MAX_CONCURRENCY = 3
#: Extra delay between recognitions to space out bursts.
JITTER_SECONDS = 0.25


RecognizerFactory = Callable[[], Any]


class ShazamFingerprinter(IFingerprinter):
    """Async-only fingerprinter backed by the ``shazamio`` service."""

    def __init__(
        self,
        *,
        recognizer_factory: RecognizerFactory | None = None,
        max_concurrency: int = MAX_CONCURRENCY,
        jitter_seconds: float = JITTER_SECONDS,
        timeout_seconds: float = 15.0,
        max_consecutive_failures: int = 5,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        if jitter_seconds < 0:
            raise ValueError("jitter_seconds must not be negative")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if max_consecutive_failures < 1:
            raise ValueError("max_consecutive_failures must be at least 1")
        self._recognizer_factory = recognizer_factory or self._default_factory
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._jitter_seconds = jitter_seconds
        self._timeout_seconds = timeout_seconds
        self._max_consecutive_failures = max_consecutive_failures
        self._recognizer: Any | None = None
        self._consecutive_failures: int = 0
        self._circuit_open: bool = False

    # ------------------------------------------------------------------ API

    @property
    def is_circuit_open(self) -> bool:
        """True when consecutive timeouts/errors have opened the circuit breaker."""
        return self._circuit_open

    def reset_circuit_breaker(self) -> None:
        """Reset the consecutive failure count and close the circuit breaker."""
        self._consecutive_failures = 0
        self._circuit_open = False

    def compute(self, audio: AudioBuffer) -> str:
        """Stable content fingerprint (sha256 of the PCM bytes)."""
        return hashlib.sha256(audio.pcm_bytes).hexdigest()

    def identify(self, audio: AudioBuffer) -> Any | None:
        """Sync seam: unsupported — Shazam recognition is async-only."""
        LOGGER.debug(
            "ShazamFingerprinter.identify is sync-unsupported; use identify_async"
        )
        return None

    async def identify_async(self, audio: AudioBuffer) -> TrackReference | None:
        """Recognize one snippet; ``None`` means "no confident match"."""
        if self._circuit_open:
            LOGGER.warning("Shazam circuit breaker open; skipping recognition call")
            return None

        try:
            recognizer = self._ensure_recognizer()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            LOGGER.warning("Shazam recognizer unavailable: %s", exc)
            return None

        async with self._semaphore:
            if self._circuit_open:
                LOGGER.warning(
                    "Shazam circuit breaker opened while queued; skipping recognition call"
                )
                return None

            wav_bytes = pcm_to_wav(audio)
            if self._jitter_seconds:
                await asyncio.sleep(random.uniform(0.05, self._jitter_seconds))
            try:
                result = await asyncio.wait_for(
                    self._recognize(recognizer, wav_bytes),
                    timeout=self._timeout_seconds,
                )
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                self._consecutive_failures += 1
                LOGGER.warning(
                    "Shazam recognition timed out after %.1fs (failure %d/%d)",
                    self._timeout_seconds,
                    self._consecutive_failures,
                    self._max_consecutive_failures,
                )
                if self._consecutive_failures >= self._max_consecutive_failures:
                    self._circuit_open = True
                    LOGGER.warning(
                        "Shazam circuit breaker opened after %d consecutive failures; skipping subsequent calls",
                        self._consecutive_failures,
                    )
                return None
            except Exception as exc:
                self._consecutive_failures += 1
                LOGGER.debug(
                    "Shazam recognition failed (failure %d/%d): %s",
                    self._consecutive_failures,
                    self._max_consecutive_failures,
                    exc,
                )
                if self._consecutive_failures >= self._max_consecutive_failures:
                    self._circuit_open = True
                    LOGGER.warning(
                        "Shazam circuit breaker opened after %d consecutive failures; skipping subsequent calls",
                        self._consecutive_failures,
                    )
                return None

        self._consecutive_failures = 0
        return self._reference_from_result(result)

    # ------------------------------------------------------------ internals

    @staticmethod
    def _default_factory() -> Any:
        from shazamio import Shazam  # lazy: heavy dependency graph

        return Shazam()

    def _ensure_recognizer(self) -> Any:
        if self._recognizer is None:
            self._recognizer = self._recognizer_factory()
        return self._recognizer

    @staticmethod
    async def _recognize(recognizer: Any, wav_bytes: bytes) -> Any:
        recognize = getattr(recognizer, "recognize", None)
        if recognize is None:
            recognize = recognizer.full_recognize
        return await recognize(wav_bytes)

    @staticmethod
    def _reference_from_result(result: Any) -> TrackReference | None:
        if not isinstance(result, dict):
            return None
        track = result.get("track")
        if not isinstance(track, dict):
            return None
        title = str(track.get("title") or "").strip()
        subtitle = str(track.get("subtitle") or "").strip()
        if not title or not subtitle:
            return None
        try:
            return TrackReference(
                artist=subtitle,
                title=title,
                confidence=1.0,
            )
        except (TypeError, ValueError):
            return None


def pcm_to_wav(audio: AudioBuffer) -> bytes:
    """Wrap mono float32 PCM into a 16-bit WAV container in memory via ``soundfile``."""
    if audio.sample_rate <= 0:
        raise FingerprintError("audio sample rate must be positive")
    count = len(audio.pcm_bytes) // 4
    samples = np.frombuffer(audio.pcm_bytes[: count * 4], dtype="<f4")
    clean = np.clip(
        np.nan_to_num(samples, nan=0.0, posinf=1.0, neginf=-1.0),
        -1.0,
        1.0,
    )
    buffer = io.BytesIO()
    sf.write(buffer, clean, audio.sample_rate, format="WAV", subtype="PCM_16")
    return buffer.getvalue()


__all__ = ["MAX_CONCURRENCY", "ShazamFingerprinter", "pcm_to_wav"]
