"""Regression tests for two review findings on the shared rate bucket, each failing on the code before its fix.

Batched stores (PostgreSQL) keep corrections upward and downward apart, because the store converts them at different rates and a
net of zero would drop the difference. The admission deadline covers taking a reservation back after a park, not only the wait.
"""

from __future__ import annotations

import asyncio

import pytest

from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.embedding_gateway import EmbeddingRateLimited
from tests.support.rate_bucket_fakes import FakeStore, make_bucket, run_virtual

LIMITS = rb.RateLimits(tpm=200_000)


def test_a_batch_keeps_corrections_up_and_down_apart_instead_of_netting_them() -> None:
    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS, batch_writes=True)
        sent: list[tuple[str, str]] = []
        real_call = b.engine.call

        async def record(key: rb.BucketKey, args: dict[str, str]) -> rb.Reply:
            if args["op"] == "SETTLE":
                sent.append((args["cost_r"], args["cost_t"]))
            return await real_call(key, args)

        b.engine.call = record  # type: ignore[method-assign]
        b.writes.settle(0.0, 1.0, ok=False, epoch=-1)  # a correction upward ...
        b.writes.settle(0.0, -1.0, ok=False, epoch=-1)  # ... and one downward, which a sum would cancel
        await b.drain()
        assert sorted(t for _, t in sent) == ["-1", "1"], sent

    run_virtual(main)


def test_an_ok_settle_goes_with_one_call_when_corrections_go_both_ways() -> None:
    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS, batch_writes=True)
        sent: list[dict[str, str]] = []
        real_call = b.engine.call

        async def record(key: rb.BucketKey, args: dict[str, str]) -> rb.Reply:
            if args["op"] == "SETTLE":
                sent.append(args)
            return await real_call(key, args)

        b.engine.call = record  # type: ignore[method-assign]
        b.writes.settle(0.0, 5.0, ok=True, epoch=3)
        b.writes.settle(0.0, -2.0, ok=True, epoch=3)
        await b.drain()
        assert len(sent) == 2 and sum(1 for a in sent if a["ok"] == "1") == 1, sent

    run_virtual(main)


def test_taking_the_reservation_back_after_a_pause_cannot_run_past_the_admission_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rb, "MAX_ADMIT_WAIT_S", 5.0)

    async def main() -> None:
        store = FakeStore()
        b = make_bucket(store, "p0", LIMITS)
        store.responses = [rb.Reply(ops.PAUSED, (1_000_000, 0), False, 0, "", "")]

        async def release() -> None:
            return None

        async def reacquire() -> None:
            await asyncio.sleep(10_000)  # another record holds the byte budget

        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with pytest.raises(EmbeddingRateLimited):
            await b.admit(rb.Cost(1, 100), allowance=rb.AdmitAllowance(limit_s=120, release=release, reacquire=reacquire))
        # wall-clock-ok: loop.time() is the virtual-time loop's own clock, not the host's
        assert loop.time() - t0 <= 5.5, loop.time() - t0

    run_virtual(main)
