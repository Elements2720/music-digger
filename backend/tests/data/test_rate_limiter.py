"""Tests for the async token bucket and retry helpers."""

from __future__ import annotations

import httpx
import pytest
from fakes import FakeClock

from data.datasources.remote.rate_limiter import (
    AsyncTokenBucket,
    exponential_backoff,
    retry_after_seconds,
)


async def test_itunes_bucket_serializes_requests_to_18_per_minute(
    fake_clock: FakeClock,
) -> None:
    bucket = AsyncTokenBucket(
        18 / 60.0,
        capacity=1.0,
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    waits = [await bucket.acquire() for _ in range(3)]
    spacing = 60 / 18
    assert waits[0] == 0.0
    assert waits[1] == pytest.approx(spacing, rel=1e-6)
    assert waits[2] == pytest.approx(spacing, rel=1e-6)
    assert fake_clock.now == pytest.approx(2 * spacing, rel=1e-6)


async def test_deezer_bucket_allows_burst_of_eight_per_second(
    fake_clock: FakeClock,
) -> None:
    bucket = AsyncTokenBucket(
        8.0,
        capacity=8.0,
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    waited = [await bucket.acquire() for _ in range(9)]
    assert waited[:8] == [0.0] * 8
    assert waited[8] == pytest.approx(1 / 8)


async def test_bucket_refills_over_time(fake_clock: FakeClock) -> None:
    bucket = AsyncTokenBucket(
        2.0,
        capacity=1.0,
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    await bucket.acquire()
    await bucket.acquire()
    assert fake_clock.now == pytest.approx(0.5)
    # Nothing is consumed while the bucket sits idle.
    assert await bucket.acquire() == pytest.approx(0.5)


def test_bucket_rejects_invalid_configuration() -> None:
    with pytest.raises(ValueError, match="rate_per_second"):
        AsyncTokenBucket(0)
    with pytest.raises(ValueError, match="capacity"):
        AsyncTokenBucket(1.0, capacity=0)


async def test_bucket_rejects_oversized_and_nonpositive_requests() -> None:
    bucket = AsyncTokenBucket(1.0, capacity=2.0)
    with pytest.raises(ValueError, match="capacity"):
        await bucket.acquire(3.0)
    with pytest.raises(ValueError, match="positive"):
        await bucket.acquire(0)


def test_retry_after_seconds_parses_numeric_and_falls_back() -> None:
    numeric = httpx.Response(
        429,
        headers={"Retry-After": "7"},
        request=httpx.Request("GET", "https://example.test"),
    )
    empty = httpx.Response(
        429,
        request=httpx.Request("GET", "https://example.test"),
    )
    garbage = httpx.Response(
        429,
        headers={"Retry-After": "not-a-number"},
        request=httpx.Request("GET", "https://example.test"),
    )
    assert retry_after_seconds(numeric, 1.0) == pytest.approx(7.0)
    assert retry_after_seconds(empty, 1.0) == 1.0
    assert retry_after_seconds(garbage, 1.0) == 1.0


def test_exponential_backoff_grows_and_is_capped() -> None:
    assert exponential_backoff(0) == 1.0
    assert exponential_backoff(1) == 2.0
    assert exponential_backoff(3) == 8.0
    assert exponential_backoff(20) == 60.0
    with pytest.raises(ValueError):
        exponential_backoff(-1)


async def test_bucket_preserves_token_credit_across_cancellation_and_oversleep(
    fake_clock: FakeClock,
) -> None:
    import asyncio

    cancel_first = True

    async def flaky_sleep(seconds: float) -> None:
        nonlocal cancel_first
        if cancel_first:
            cancel_first = False
            fake_clock.now += 0.2
            raise asyncio.CancelledError
        # Oversleep by +0.3s beyond requested wait
        fake_clock.sleeps.append(seconds)
        fake_clock.now += seconds + 0.3

    bucket = AsyncTokenBucket(
        1.0,
        capacity=2.0,
        clock=fake_clock,
        sleep=flaky_sleep,
    )
    # Consume 1.5 of 2.0 tokens -> 0.5 token credit remains at t=0.0
    assert await bucket.acquire(1.5) == 0.0

    # Cancelled partway (+0.2s): 0.5 prior credit + 0.2 accrued = 0.7 tokens preserved
    with pytest.raises(asyncio.CancelledError):
        await bucket.acquire(1.0)

    # Next acquire(1.0) only needs 0.3s wait; flaky_sleep oversleeps by +0.3s -> 0.3 credit left
    waited = await bucket.acquire(1.0)
    assert waited == pytest.approx(0.3)
    # The 0.3 oversleep credit must NOT have been wiped to 0.0!
    assert await bucket.acquire(0.3) == 0.0


async def test_bucket_penalize_enforces_cooldown_and_clears_burst_surplus(
    fake_clock: FakeClock,
) -> None:
    bucket = AsyncTokenBucket(
        8.0,
        capacity=8.0,
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )
    bucket.penalize(5.0)
    # Must wait the full 5.0s penalty even though bucket started full with 8 burst tokens
    assert await bucket.acquire(1.0) == pytest.approx(5.0)
    # And must NOT unleash a 7-token free burst immediately at t=5.0
    assert await bucket.acquire(1.0) == pytest.approx(1.0 / 8.0)


async def test_tenacity_retry_helper_adds_jitter_and_caps_retry_after(
    fake_clock: FakeClock,
) -> None:
    from data.datasources.remote.retry import (
        RetryableRemoteError,
        build_async_retrying,
    )

    bucket = AsyncTokenBucket(
        10.0,
        capacity=5.0,
        clock=fake_clock,
        sleep=fake_clock.sleep,
    )

    attempts = 0
    retrying = build_async_retrying(
        max_retries=2,
        sleep=fake_clock.sleep,
        retry_predicate=lambda exc: isinstance(exc, RetryableRemoteError),
        initial=1.0,
        max_backoff=60.0,
        jitter=0.5,
        max_retry_after=120.0,
        rate_limiter=bucket,
    )
    async for attempt in retrying:
        with attempt:
            attempts += 1
            if attempts == 1:
                resp = httpx.Response(
                    429,
                    headers={"Retry-After": "99999"},
                    request=httpx.Request("GET", "https://example.test"),
                )
                raise RetryableRemoteError(
                    "rate limited",
                    status_code=429,
                    response=resp,
                    is_rate_limit=True,
                )
            if attempts == 2:
                raise RetryableRemoteError("server error", status_code=503)

    assert attempts == 3
    assert fake_clock.sleeps[0] == pytest.approx(120.0)
    assert 2.0 <= fake_clock.sleeps[1] <= 2.5

