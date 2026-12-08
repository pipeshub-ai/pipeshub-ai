"""``begin_attempt`` tells the key's window how long a batch waited for bytes and for the bucket, and how many batches are at the bucket."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.modules.transformers import embed_admission as ea
from app.services.llm_gateway import embed_window as ew
from app.services.llm_gateway.rate_bucket import Cost, RateLimits

if TYPE_CHECKING:
    from collections.abc import Iterator


class FakeBudget:
    def __init__(self, delay: float) -> None:
        self.delay = delay

    async def reserve(self, nbytes: int) -> object:
        await asyncio.sleep(self.delay)
        return SimpleNamespace(release=lambda: None)


class FakeBucket:
    def __init__(self, delay: float, window: ew.EmbedWindow) -> None:
        self.delay = delay
        self.window = window
        self.seen_waiting: list[int] = []

    async def admit(self, cost: Cost, *, allowance: object = None) -> object:
        self.seen_waiting.append(self.window.snapshot().waiting_batches)
        await asyncio.sleep(self.delay)
        return object()

    async def members(self) -> tuple[int, int]:
        return 1, 1


def _adapter(bucket: FakeBucket) -> SimpleNamespace:
    return SimpleNamespace(
        key="signals-key", limits=RateLimits(tpm=100_000), bucket=bucket, cost=lambda texts, exact: Cost(1, 10),
    )


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    ew.reset_windows_for_tests()
    yield
    ew.reset_windows_for_tests()


async def _attempt(byte_delay: float, bucket_delay: float) -> ew.Headroom:
    window = ew.window_for("signals-key", lambda: RateLimits(tpm=100_000))
    bucket = FakeBucket(bucket_delay, window)
    import app.modules.transformers.embed_admission as module

    original = module.vector_budget
    module.vector_budget = lambda: FakeBudget(byte_delay)  # type: ignore[assignment]
    try:
        await ea.begin_attempt(_adapter(bucket), ["a text"], dims=8, extra_bytes=0, slept_s=0.0)
    finally:
        module.vector_budget = original
    assert bucket.seen_waiting == [1]  # the batch counted as waiting at the bucket while it was in its queue
    return window.snapshot()


async def test_byte_wait_and_bucket_wait_are_measured_apart() -> None:
    h = await _attempt(byte_delay=0.12, bucket_delay=0.0)
    assert h.byte_wait_s >= 0.1 and h.bucket_wait_s < 0.05
    assert h.zero_wait_admissions == 1  # waited for bytes only: granted with no bucket wait
    assert h.waiting_batches == 0


async def test_a_bucket_wait_is_not_a_zero_wait_admission() -> None:
    h = await _attempt(byte_delay=0.0, bucket_delay=0.12)
    assert h.bucket_wait_s >= 0.1 and h.byte_wait_s < 0.05
    assert h.admissions == 1 and h.zero_wait_admissions == 0
