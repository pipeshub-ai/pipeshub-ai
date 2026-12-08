"""``RateBucket.debit_threadsafe`` hands a debit from any thread to the home loop, where the write state lives.

It relies on the write buffer posting a call made off the home loop; these tests fail if it stops doing so."""

from __future__ import annotations

import asyncio
import threading

from app.services.llm_gateway import rate_bucket as rb
from tests.support.rate_bucket_fakes import FakeStore, make_bucket


async def test_a_debit_from_a_worker_thread_is_applied_on_the_home_loop_thread() -> None:
    rb.set_home_loop(asyncio.get_running_loop())
    bucket = make_bucket(FakeStore(), "p0", rb.RateLimits(rpm=60_000))
    seen: list[int] = []
    real = bucket.writes._debit_now

    def spy(kind: str, cost: rb.Cost) -> None:
        seen.append(threading.get_ident())
        real(kind, cost)

    bucket.writes._debit_now = spy  # type: ignore[method-assign]
    await asyncio.get_running_loop().run_in_executor(None, lambda: bucket.debit_threadsafe(rb.Cost(1, 10), kind="query"))
    await bucket.drain()
    assert seen == [threading.get_ident()]  # the home loop's thread, not the worker's
