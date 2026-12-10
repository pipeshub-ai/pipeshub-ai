"""The permit an index gate grants: the identity of an admitted record from its admission to its landing.

The gate counts the warm-start permits (the first ``warm_start`` it grants) that have neither landed nor been released.
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from app.services.messaging import consumer_concurrency as cc
from app.services.resource_governor.gate import AdmissionGate
from app.services.resource_governor.models import Limits, ParseTier, Pool
from app.services.resource_governor.registry import LimitRegistry
from app.utils import indexing_timing as timing

POOL = Pool.INDEX_LIGHT


def _gate(limit: int = 8, warm_start: int = 4) -> AdmissionGate:
    return AdmissionGate(POOL, LimitRegistry(Limits(values=dict.fromkeys(Pool, limit))), warm_start=warm_start)


@pytest.mark.asyncio
async def test_a_permit_is_a_distinct_identity_and_the_first_ones_are_warm() -> None:
    gate = _gate(limit=8, warm_start=3)
    permits = [await gate.acquire() for _ in range(5)]
    assert [p.id for p in permits] == [1, 2, 3, 4, 5]
    assert [p.warm for p in permits] == [True, True, True, False, False]
    assert gate.snapshot().warm_unlanded == 3


@pytest.mark.asyncio
async def test_landing_in_any_order_counts_each_warm_permit_once() -> None:
    gate = _gate()
    permits = [await gate.acquire() for _ in range(4)]
    for landed, expected in ((permits[2], 3), (permits[0], 2), (permits[0], 2), (permits[3], 1), (permits[1], 0)):
        landed.land()
        assert gate.snapshot().warm_unlanded == expected


@pytest.mark.asyncio
async def test_a_refill_that_lands_first_does_not_stand_in_for_a_warm_record() -> None:
    gate = _gate(limit=4, warm_start=2)
    first, second = await gate.acquire(), await gate.acquire()
    gate.release(permit=first)  # a warm record finishes at once
    refill = await gate.acquire()
    assert not refill.warm
    refill.land()
    assert gate.snapshot().warm_unlanded == 1, "the second warm record has not landed"
    second.land()
    assert gate.snapshot().warm_unlanded == 0


@pytest.mark.asyncio
async def test_a_permit_released_without_landing_does_not_leak() -> None:
    gate = _gate()
    permits = [await gate.acquire() for _ in range(3)]
    for permit in permits:
        gate.release(permit=permit)  # the record failed or was cancelled before it embedded
    assert gate.snapshot().warm_unlanded == 0
    assert gate.in_use == 0


@pytest.mark.asyncio
async def test_a_slot_that_raises_gives_its_permit_back_without_landing() -> None:
    gate = _gate()
    with pytest.raises(RuntimeError):
        async with gate.slot() as admitted:
            assert admitted and gate.snapshot().warm_unlanded == 1
            raise RuntimeError("the record failed")
    assert gate.snapshot().warm_unlanded == 0 and gate.in_use == 0


@pytest.mark.asyncio
async def test_an_acquire_cancelled_while_waiting_never_becomes_a_permit() -> None:
    gate = _gate(limit=1, warm_start=4)
    held = await gate.acquire()
    waiter = asyncio.create_task(gate.acquire())
    await asyncio.sleep(0.01)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert gate.snapshot().warm_unlanded == 1
    held.land()
    assert gate.snapshot().warm_unlanded == 0


@pytest.mark.asyncio
async def test_a_timed_out_acquire_is_none_and_counts_nothing() -> None:
    gate = _gate(limit=1, warm_start=4)
    await gate.acquire()
    assert await gate.acquire(timeout=0.01) is None
    assert gate.snapshot().warm_unlanded == 1


@pytest.mark.asyncio
async def test_a_gate_with_no_warm_start_counts_none() -> None:
    gate = _gate(warm_start=0)
    permit = await gate.acquire()
    assert not permit.warm and gate.snapshot().warm_unlanded == 0


@pytest.mark.asyncio
async def test_landing_from_another_thread() -> None:
    gate = _gate()
    permits = [await gate.acquire() for _ in range(4)]
    threads = [threading.Thread(target=p.land) for p in permits]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert gate.snapshot().warm_unlanded == 0


@pytest.mark.asyncio
async def test_two_orgs_share_one_gate_and_each_record_lands_by_its_own_permit() -> None:
    gate = _gate(limit=6, warm_start=4)
    held = {}
    for record in ("a1", "b1", "a2", "b2"):  # records of two orgs, interleaved
        held[record] = await gate.acquire()
    held["a1"].land()
    gate.release(permit=held["b2"])  # org b's second record failed before it embedded
    assert gate.snapshot().warm_unlanded == 2
    held["b1"].land()
    held["a2"].land()
    assert gate.snapshot().warm_unlanded == 0


@pytest.mark.asyncio
async def test_the_load_reading_carries_completions_and_the_warm_count() -> None:
    gate = _gate()
    first = await gate.acquire()
    second = await gate.acquire()
    gate.release(permit=first)
    load = gate.snapshot()
    assert (load.in_use, load.completions, load.warm_unlanded) == (1, 1, 1)
    gate.release(permit=second)
    assert gate.snapshot().completions == 2


# -- from the index admission to the record's first embedding batch -------------------------------------------------------------


class _Governor:
    def __init__(self, gate: AdmissionGate) -> None:
        self._gate = gate
        self.ceilings = SimpleNamespace(index_light=8)

    def gate(self, _pool: Pool) -> AdmissionGate:
        return self._gate


@pytest.mark.asyncio
async def test_a_record_lands_its_permit_when_it_sends_its_first_embedding_batch() -> None:
    gate = _gate()
    host = SimpleNamespace(governor=_Governor(gate), stage_admission=None, priority_lane=None)
    admission = await cc.acquire_index_slot(host, ParseTier.LIGHT)
    assert admission.permit is not None and admission.permit.warm
    timeline, token = timing.begin_record("r1", "newRecord", "light")
    try:
        timeline.mark(timing.ADMITTED)
        timeline.permit = admission.permit
        assert gate.snapshot().warm_unlanded == 1
        timing.note_embed_started()
        assert gate.snapshot().warm_unlanded == 0
    finally:
        timing._current.reset(token)
    admission._release()
    assert gate.in_use == 0


@pytest.mark.asyncio
async def test_an_admission_released_before_its_record_embedded_leaves_no_warm_permit() -> None:
    gate = _gate()
    host = SimpleNamespace(governor=_Governor(gate), stage_admission=None, priority_lane=None)
    admission = await cc.acquire_index_slot(host, ParseTier.LIGHT)
    assert gate.snapshot().warm_unlanded == 1
    admission._release()
    assert gate.snapshot().warm_unlanded == 0


@pytest.mark.asyncio
async def test_a_permit_released_into_another_gate_ends_nothing_there() -> None:
    mine, other = _gate(), _gate()
    own = await mine.acquire()
    foreign = await other.acquire()  # the same id in its own gate
    assert own.id == foreign.id
    mine.release(permit=foreign)
    assert mine.snapshot().warm_unlanded == 1, "the foreign permit does not end this gate's warm permit"
    assert other.snapshot().warm_unlanded == 1
    mine.release(permit=own)
    assert mine.snapshot().warm_unlanded == 0


def test_a_timeline_that_is_admitted_with_a_permit_lands_it_at_the_first_embedding_batch() -> None:
    async def run() -> None:
        gate = _gate()
        permit = await gate.acquire()
        timeline, token = timing.begin_record("r2", "newRecord", "light")
        try:
            timeline.admit(permit)
            assert timeline.has_mark(timing.ADMITTED) and gate.snapshot().warm_unlanded == 1
            timing.note_embed_started()
            assert gate.snapshot().warm_unlanded == 0
        finally:
            timing._current.reset(token)

    asyncio.run(run())


@pytest.mark.parametrize(
    "path",
    ["app/services/messaging/redis_streams/indexing_consumer.py", "app/services/messaging/kafka/consumer/indexing_consumer.py"],
)
def test_both_indexing_consumers_hand_the_index_permit_to_the_timeline(path) -> None:
    """Without this call no record ever lands and the first growth waits for every warm-start record to finish."""
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).resolve().parents[4] / path).read_text())
    calls = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "admit"
        and isinstance(n.func.value, ast.Name) and n.func.value.id == "timeline"
        and len(n.args) == 1 and ast.unparse(n.args[0]) == "index_admission.permit"
    ]
    assert len(calls) == 1, f"{path} must call timeline.admit(index_admission.permit) once, after the index admission"


@pytest.mark.asyncio
async def test_a_class_admission_released_without_landing_gives_back_its_warm_place(monkeypatch) -> None:
    from app.capacity.classes import CostClass

    gate = _gate()
    host = SimpleNamespace(governor=_Governor(gate), stage_admission=None, priority_lane=None)

    class Ordered:
        released = 0

        def release(self) -> None:
            self.released += 1

    ordered = Ordered()

    async def order_index(*_a, **_kw):  # noqa: ANN202
        return ordered

    monkeypatch.setattr(cc.wiring, "order_index", order_index)
    admission = await cc.acquire_index_slot(host, next(iter(CostClass)))
    assert admission.permit is not None and gate.snapshot().warm_unlanded == 1
    admission._release()
    assert gate.snapshot().warm_unlanded == 0 and gate.in_use == 0 and ordered.released == 1
