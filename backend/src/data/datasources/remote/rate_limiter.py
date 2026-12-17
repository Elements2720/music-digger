"""Async token-bucket rate limiting shared by remote providers."""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

Clock = Callable[[], float]
Sleep = Callable[[float], Awaitable[None]]


class AsyncTokenBucket:
    """A concurrency-safe token bucket with cancellation-safe credit & cooldowns.

    ``capacity`` controls burst size. iTunes uses ``capacity=1`` so metadata
    requests are serialized, while Deezer can use a small burst up to 8 req/s.
    """

    def __init__(
        self,
        rate_per_second: float,
        *,
        capacity: float = 1.0,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be positive")
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._rate = float(rate_per_second)
        self._capacity = float(capacity)
        self._clock = clock
        self._sleep = sleep
        self._tokens = float(capacity)
        now = clock()
        self._last_refill = now
        self._blocked_until = now
        self._lock = asyncio.Lock()

    @property
    def rate_per_second(self) -> float:
        """Refill rate."""
        return self._rate

    @property
    def capacity(self) -> float:
        """Maximum burst size."""
        return self._capacity

    def penalize(self, delay_seconds: float) -> None:
        """Enforce a cooldown of at least ``delay_seconds`` before the next token."""
        if isinstance(delay_seconds, bool) or not isinstance(
            delay_seconds, (int, float)
        ):
            raise TypeError("delay_seconds must be a number")
        delay = float(delay_seconds)
        if not math.isfinite(delay) or delay < 0.0:
            raise ValueError("delay_seconds must be a non-negative finite number")
        if delay == 0.0:
            return
        now = self._clock()
        ready_at = now + delay
        if ready_at > self._blocked_until:
            self._blocked_until = ready_at
        # Ensure at most one token has refilled when ready_at arrives (preventing
        # burst floods after a 429 cooldown) without shortening an existing deficit.
        one_token_start = ready_at - (min(1.0, self._capacity) / self._rate)
        if one_token_start > self._last_refill:
            self._tokens = 0.0
            self._last_refill = one_token_start
        else:
            self._tokens = min(
                self._tokens,
                max(0.0, self._capacity - delay * self._rate),
            )

    async def acquire(self, tokens: float = 1.0) -> float:
        """Wait until ``tokens`` are available and return the waited seconds."""
        if tokens <= 0:
            raise ValueError("tokens must be positive")
        if tokens > self._capacity:
            raise ValueError("tokens must not exceed the bucket capacity")

        async with self._lock:
            now = self._clock()
            if now > self._last_refill:
                elapsed = now - self._last_refill
                self._tokens = min(
                    self._capacity,
                    self._tokens + elapsed * self._rate,
                )
                self._last_refill = now

            if self._tokens >= tokens and now >= self._blocked_until:
                self._tokens -= tokens
                return 0.0

            deficit = max(0.0, tokens - self._tokens)
            refill_anchor = max(now, self._last_refill)
            token_ready_at = refill_anchor + (deficit / self._rate)
            ready_at = max(token_ready_at, self._blocked_until)
            wait_seconds = max(0.0, ready_at - now)
            if wait_seconds > 0.0:
                await self._sleep(wait_seconds)
            after = self._clock()
            if after > self._last_refill:
                self._tokens = min(
                    self._capacity,
                    self._tokens + (after - self._last_refill) * self._rate,
                )
                self._last_refill = after
            self._tokens = max(0.0, self._tokens - tokens)
            return wait_seconds


def parse_retry_after_header(
    response: httpx.Response | None,
    *,
    max_seconds: float = 120.0,
) -> float | None:
    """Parse ``Retry-After`` header if present & valid (clamped to ``max_seconds``)."""
    if response is None:
        return None
    cap = max(0.0, float(max_seconds))
    value = response.headers.get("Retry-After")
    if not value:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        numeric = float(text)
        if math.isfinite(numeric):
            return min(cap, max(0.0, numeric))
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return min(cap, max(0.0, (retry_at - datetime.now(UTC)).total_seconds()))


def retry_after_seconds(
    response: httpx.Response,
    default: float,
    *,
    max_seconds: float = 120.0,
) -> float:
    """Read ``Retry-After`` as seconds (clamped to ``max_seconds``)."""
    cap = max(0.0, float(max_seconds))
    parsed = parse_retry_after_header(response, max_seconds=cap)
    if parsed is not None:
        return parsed
    return min(cap, max(0.0, default))


def exponential_backoff(
    attempt: int,
    *,
    base_seconds: float = 1.0,
    factor: float = 2.0,
    max_seconds: float = 60.0,
) -> float:
    """Return a deterministic exponential delay for zero-based ``attempt``."""
    if attempt < 0:
        raise ValueError("attempt must not be negative")
    return min(max_seconds, base_seconds * (factor**attempt))
