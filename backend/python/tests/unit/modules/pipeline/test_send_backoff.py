"""``backoff_delay``: the wait before a document's next send."""

import random

import pytest

from app.modules.pipeline.pause_budget import (
    BACKOFF_BASE_S,
    BACKOFF_FACTOR,
    BACKOFF_JITTER,
    BACKOFF_MAX_S,
    backoff_delay,
)


def test_the_second_send_waits_a_base_delay_and_the_third_an_exponentially_longer_one() -> None:
    rng = random.Random(1)
    first = [backoff_delay(1, rng=rng) for _ in range(200)]
    second = [backoff_delay(2, rng=rng) for _ in range(200)]
    assert min(first) >= BACKOFF_BASE_S and max(first) <= BACKOFF_BASE_S * BACKOFF_JITTER
    assert min(second) >= BACKOFF_BASE_S * BACKOFF_FACTOR and max(second) <= BACKOFF_BASE_S * BACKOFF_FACTOR * BACKOFF_JITTER
    assert min(second) > max(first), "the third send always waits longer than the second did"
    assert len({round(x, 3) for x in first}) > 50, "jitter spreads the documents out"


def test_a_providers_retry_after_is_a_floor_and_is_clamped() -> None:
    rng = random.Random(2)
    assert backoff_delay(1, retry_after_s=500, rng=rng) == 500
    assert backoff_delay(1, retry_after_s=5, rng=rng) >= BACKOFF_BASE_S
    assert backoff_delay(1, retry_after_s=10**9, rng=rng) == BACKOFF_MAX_S
    for junk in (None, -3, float("nan"), True, "10"):
        assert BACKOFF_BASE_S <= backoff_delay(1, retry_after_s=junk, rng=rng) <= BACKOFF_BASE_S * BACKOFF_JITTER  # type: ignore[arg-type]


def test_a_provider_slow_to_fail_is_given_longer() -> None:
    rng = random.Random(3)
    assert backoff_delay(1, latency_s=60, rng=rng) >= 120
    assert backoff_delay(1, latency_s=1, rng=rng) < 60
    assert backoff_delay(1, latency_s=10_000, rng=rng) <= 300 * BACKOFF_JITTER, "the latency term is capped"
    for junk in (None, -1, 0, float("inf"), True):
        assert backoff_delay(1, latency_s=junk, rng=rng) <= BACKOFF_BASE_S * BACKOFF_JITTER  # type: ignore[arg-type]


@pytest.mark.parametrize("sends", range(0, 12))
def test_the_delay_is_bounded_and_never_shrinks(sends: int) -> None:
    rng = random.Random(sends)
    assert 0 < backoff_delay(sends, rng=rng) <= BACKOFF_MAX_S


def test_the_jitter_never_goes_past_one_and_a_half() -> None:
    """the bounds are written as numbers here, not as the module's own constants."""
    rng = random.Random(20261129)
    for sends, base in ((1, 30.0), (2, 120.0)):
        samples = [backoff_delay(sends, rng=rng) for _ in range(500)]
        assert min(samples) >= base and max(samples) <= base * 1.5
