"""A batch that queued a long time in the fair queue and then meets ONE provider pause must
not be handed back, because admission (queue) wait is not spent from the retry allowance. Real admitter, virtual clock."""

from __future__ import annotations

import asyncio

import pytest

from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.embedding_gateway import EmbeddingRateLimited
from tests.support.rate_bucket_fakes import FakeStore, make_bucket, run_virtual


def _busy(us: int) -> rb.Reply:
    return rb.Reply(ops.BUSY, (us,), False, 0, "", "")


def test_long_queue_wait_then_one_pause_is_not_a_hand_back() -> None:
    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", rb.RateLimits(tpm=200_000))
        # 25 BUSY replies of 2 s keep the waiter in the queue for ~50 s, then one 15 s pause, then the real rules.
        store.responses = [_busy(2_000_000)] * 25 + [rb.Reply(ops.PAUSED, (15_000_000, 1), False, 0, "", "")]
        allowance = rb.AdmitAllowance(limit_s=60.0)  # what begin_attempt passes for a fresh batch (slept_s = 0)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        ticket = await b.admit(rb.Cost(1, 100), allowance=allowance)
        assert ticket.epoch >= 0, "admitted after the pause"
        assert loop.time() - t0 >= 50

    run_virtual(main)


def test_control_short_queue_wait_then_the_same_pause_is_admitted() -> None:
    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", rb.RateLimits(tpm=200_000))
        store.responses = [rb.Reply(ops.PAUSED, (15_000_000, 1), False, 0, "", "")]
        ticket = await b.admit(rb.Cost(1, 100), allowance=rb.AdmitAllowance(limit_s=60.0))
        assert ticket.epoch >= 0

    run_virtual(main)


def test_throttle_pauses_inside_one_admission_still_count_toward_the_hand_back() -> None:
    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", rb.RateLimits(tpm=200_000))
        store.responses = [rb.Reply(ops.PAUSED, (40_000_000, i + 1), False, 0, "", "") for i in range(6)]
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with pytest.raises(EmbeddingRateLimited):
            await b.admit(rb.Cost(1, 100), allowance=rb.AdmitAllowance(limit_s=60.0))
        # wall-clock-ok: loop.time() is the virtual-time loop's own clock, not the host's
        assert loop.time() - t0 <= 120, f"handed back only after {loop.time() - t0:.0f} s of pauses"

    run_virtual(main)
