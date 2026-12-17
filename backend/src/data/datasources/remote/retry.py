"""Shared ``tenacity`` async HTTP retry helpers with jitter and ``Retry-After`` cap."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Final

import httpx
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)
from tenacity.wait import wait_base

from .rate_limiter import AsyncTokenBucket, Sleep, parse_retry_after_header

MAX_RETRY_AFTER_SECONDS: Final[float] = 120.0


class RetryableRemoteError(Exception):
    """Internal transient error signaling ``tenacity`` to back off and retry."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        response: httpx.Response | None = None,
        api_code: int | None = None,
        is_rate_limit: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response = response
        self.api_code = api_code
        self.is_rate_limit = is_rate_limit


class RetryAfterOrExponentialJitterWait(wait_base):
    """Honor HTTP ``Retry-After`` (capped at ``<= 120s``) or exponential jitter."""

    def __init__(
        self,
        *,
        initial: float = 1.0,
        max_backoff: float = 60.0,
        exp_base: float = 2.0,
        jitter: float = 0.5,
        max_retry_after: float = MAX_RETRY_AFTER_SECONDS,
    ) -> None:
        self._max_retry_after = max(0.0, float(max_retry_after))
        self._jitter_wait = wait_exponential_jitter(
            initial=initial,
            max=min(float(max_backoff), self._max_retry_after),
            exp_base=exp_base,
            jitter=jitter,
        )

    def __call__(self, retry_state: RetryCallState) -> float:
        exc = (
            retry_state.outcome.exception()
            if retry_state.outcome is not None
            else None
        )
        response = getattr(exc, "response", None)
        if isinstance(response, httpx.Response):
            explicit = parse_retry_after_header(
                response,
                max_seconds=self._max_retry_after,
            )
            if explicit is not None:
                return explicit
        return min(self._max_retry_after, float(self._jitter_wait(retry_state)))


def _is_rate_limit_exception(exc: BaseException | None) -> bool:
    if exc is None:
        return False
    if isinstance(exc, RetryableRemoteError):
        return exc.is_rate_limit or exc.status_code in (403, 429) or exc.api_code == 4
    status_code = getattr(exc, "status_code", None)
    if status_code in (403, 429):
        return True
    response = getattr(exc, "response", None)
    return bool(
        isinstance(response, httpx.Response) and response.status_code in (403, 429)
    )


def build_async_retrying(
    *,
    max_retries: int,
    sleep: Sleep = asyncio.sleep,
    retry_predicate: Callable[[BaseException], bool],
    initial: float = 1.0,
    max_backoff: float = 60.0,
    exp_base: float = 2.0,
    jitter: float = 0.5,
    max_retry_after: float = MAX_RETRY_AFTER_SECONDS,
    rate_limiter: AsyncTokenBucket | None = None,
) -> AsyncRetrying:
    """Build a deterministic-clock-compatible ``tenacity.AsyncRetrying`` controller."""
    if max_retries < 0:
        raise ValueError("max_retries must not be negative")

    def _before_sleep(retry_state: RetryCallState) -> None:
        if rate_limiter is None:
            return
        exc = (
            retry_state.outcome.exception()
            if retry_state.outcome is not None
            else None
        )
        if _is_rate_limit_exception(exc) and retry_state.upcoming_sleep > 0.0:
            rate_limiter.penalize(retry_state.upcoming_sleep)

    return AsyncRetrying(
        stop=stop_after_attempt(max_retries + 1),
        wait=RetryAfterOrExponentialJitterWait(
            initial=initial,
            max_backoff=max_backoff,
            exp_base=exp_base,
            jitter=jitter,
            max_retry_after=max_retry_after,
        ),
        retry=retry_if_exception(retry_predicate),
        before_sleep=_before_sleep,
        sleep=sleep,
        reraise=True,
    )


__all__ = [
    "MAX_RETRY_AFTER_SECONDS",
    "RetryAfterOrExponentialJitterWait",
    "RetryableRemoteError",
    "build_async_retrying",
]
