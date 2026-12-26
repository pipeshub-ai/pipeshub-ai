"""``PrecisionGuard.note_debts``: the one way a writer records the debt of a write that may still land.

Every entry is written before the writer goes on, a cancellation included: a cancellation that arrives while the entries are written
is raised once they are, a cancellation handler's bounded wait ends, and an entry still being written then is logged, not lost silently."""
from __future__ import annotations

import asyncio
import logging

import pytest

from app.services.vector_db import precision_guard as module
from app.services.vector_db.collection_pin import FP32, INT8
from tests.support.log_capture import logged_line
from tests.support.loop_clock import virtual_loop_time
from tests.unit.services.vector_db.test_collection_pin import _FakeDb, _guard

COLLECTION = "records"
ORG = "a" * 24


async def _world():  # noqa: ANN202
    guard, _pins, _config = _guard(_FakeDb())
    await guard.verify_batch(COLLECTION, ORG, INT8, fallback=False, intent=INT8)
    return guard, await guard.capture(COLLECTION)


async def _debts(guard) -> list:
    return await guard._pins.epochs.debts(COLLECTION, guard.scope(ORG))


def _gated(guard):  # noqa: ANN202
    """Every note waits for ``release``; ``started`` is set once the first one is in flight, ``finished`` once one is written."""
    real, started, release, finished = guard.note_debt, asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def note(*a, **k):  # noqa: ANN202
        started.set()
        await release.wait()
        await real(*a, **k)
        finished.set()

    guard.note_debt = note
    return started, release, finished


@pytest.mark.asyncio
async def test_a_cancellation_mid_note_is_raised_only_once_every_entry_is_written() -> None:
    guard, fence = await _world()
    started, release, _finished = _gated(guard)
    task = asyncio.create_task(guard.note_debts(COLLECTION, ORG, [(INT8, {"virtualRecordId": ["v1"]}), (INT8, {"virtualRecordId": ["v2"]})], fence))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    asyncio.get_running_loop().call_later(0.05, release.set)  # the notes finish after the cancellation was delivered
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(await _debts(guard)) == 2


@pytest.mark.asyncio
async def test_two_precisions_are_both_noted_when_a_cancellation_arrives_during_the_first() -> None:
    guard, fence = await _world()
    started, release, _finished = _gated(guard)
    entries = [(INT8, {"entityType": "person", "entityId": ["p1"]}), (FP32, {"entityType": "person", "entityId": ["p2"]})]
    task = asyncio.create_task(guard.note_debts(COLLECTION, ORG, entries, fence))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    asyncio.get_running_loop().call_later(0.05, release.set)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(v["precision"] for _, v in await _debts(guard)) == sorted([INT8, FP32])


@pytest.mark.asyncio
async def test_a_writer_that_is_not_cancelled_waits_for_a_slow_note_past_the_cancellation_bound(monkeypatch) -> None:
    monkeypatch.setattr(module, "CANCELLED_NOTE_TIMEOUT_SECONDS", 0.01)
    guard, fence = await _world()
    _started, release, _finished = _gated(guard)
    asyncio.get_running_loop().call_later(0.1, release.set)
    await guard.note_debts(COLLECTION, ORG, [(INT8, {"virtualRecordId": ["v1"]})], fence)
    assert len(await _debts(guard)) == 1  # no bound while not cancelled: the error raised next leaves no entry in flight


@pytest.mark.asyncio
async def test_a_cancellation_handler_waits_a_bounded_time_and_logs_an_entry_still_being_written(monkeypatch, caplog) -> None:
    monkeypatch.setattr(module, "CANCELLED_NOTE_TIMEOUT_SECONDS", 0.05)
    guard, fence = await _world()
    _started, release, finished = _gated(guard)  # never released within the bound
    with caplog.at_level(logging.ERROR):
        await asyncio.wait_for(guard.note_debts(COLLECTION, ORG, [(INT8, {"virtualRecordId": ["v1"]})], fence, cancelled=True), 5)
    logged_line(
        caplog.records, logging.ERROR,
        f"The debt entries of an unconfirmed batch in '{COLLECTION}' were still being written when its writer left",
    )
    release.set()  # the shielded write goes on and lands
    await asyncio.wait_for(finished.wait(), 5)
    assert len(await _debts(guard)) == 1


@pytest.mark.asyncio
async def test_a_second_cancellation_near_the_end_of_the_bound_does_not_restart_it(monkeypatch) -> None:
    bound = 0.2
    monkeypatch.setattr(module, "CANCELLED_NOTE_TIMEOUT_SECONDS", bound)
    virtual_loop_time(monkeypatch)  # loop time moves only by the code's own waits, so the elapsed time below is exact
    guard, fence = await _world()
    started, release, _finished = _gated(guard)  # the note outlasts the bound
    loop = asyncio.get_running_loop()
    begin = loop.time()
    task = asyncio.create_task(guard.note_debts(COLLECTION, ORG, [(INT8, {"virtualRecordId": ["v1"]})], fence, cancelled=True))
    await asyncio.wait_for(started.wait(), 5)
    loop.call_at(begin + bound * 0.9, task.cancel)  # cancelled again just before the bound ends
    await asyncio.wait_for(task, 5)  # a cancellation handler's wait ends quietly: the handler raises its own
    assert loop.time() - begin == pytest.approx(bound)  # one bound in all, not a second one from the later cancellation
    release.set()


@pytest.mark.asyncio
async def test_a_timeout_mid_note_after_a_cancellation_still_raises_the_cancellation(monkeypatch) -> None:
    monkeypatch.setattr(module, "CANCELLED_NOTE_TIMEOUT_SECONDS", 0.05)
    guard, fence = await _world()
    started, _release, _finished = _gated(guard)  # the note outlasts the bound
    task = asyncio.create_task(guard.note_debts(COLLECTION, ORG, [(INT8, {"virtualRecordId": ["v1"]})], fence))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)  # the bounded wait ends and the cancellation goes on, not a TimeoutError


@pytest.mark.asyncio
async def test_no_entries_is_a_no_op() -> None:
    guard, fence = await _world()
    await guard.note_debts(COLLECTION, ORG, [], fence)
    assert await _debts(guard) == []
