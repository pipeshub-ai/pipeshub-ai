"""Shutdown while the idle timer is mid-flush must not lose the batch it already took."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.modules.indexing import record_title_consumer as mod
from tests.unit.modules.indexing.test_record_title_consumer import (
    FakeGraph,
    FakeStore,
    _msg,
    _record,
    _writer,
)

pytestmark = pytest.mark.asyncio


async def test_closing_during_an_idle_flush_still_writes_the_batch() -> None:
    graph, store = FakeGraph(), FakeStore()
    graph.records["r1"] = _record()
    gate = asyncio.Event()
    real = store.upsert_entities_batch

    async def slow(*a: Any, **k: Any) -> Any:  # noqa: ANN401
        await gate.wait()
        return await real(*a, **k)

    store.upsert_entities_batch = slow  # type: ignore[method-assign]
    requeued: list = []

    async def requeue(messages: list) -> bool:
        requeued.extend(messages)
        return True

    writer = _writer(graph, store, flush_seconds=0.05, requeue=requeue)
    await writer.start()
    await writer.handle(_msg("r1"))
    await asyncio.sleep(0.3)  # timer fired, flush is blocked inside the write
    assert not writer._pending
    closing = asyncio.create_task(writer.aclose())
    await asyncio.sleep(0.05)
    gate.set()
    await closing
    assert store.written() or requeued, "event taken by the timer flush was lost on shutdown"


@pytest.mark.parametrize("consumer_cancels", [False, True], ids=["timer-flush", "handler-flush"])
async def test_closing_during_the_wait_before_a_requeue_keeps_the_batch(
    monkeypatch: pytest.MonkeyPatch, consumer_cancels: bool,
) -> None:
    graph, store = FakeGraph(), FakeStore()
    graph.records["r1"] = _record()
    store.failed_next = [1, 1]
    requeued: list = []

    async def requeue(messages: list) -> bool:
        requeued.extend(messages)
        return True

    monkeypatch.setattr(mod, "_RETRY_MAX_S", 3600.0)  # only the shutdown can end the wait in time
    writer = _writer(
        graph, store, requeue=requeue, max_attempts=1, retry_first_seconds=3600.0,
        batch_size=1 if consumer_cancels else 100, flush_seconds=60.0 if consumer_cancels else 0.05,
    )
    waiting = asyncio.Event()
    pause = writer._pause_before_requeue

    async def seen_pause(requeues: int) -> None:
        waiting.set()
        await pause(requeues)

    monkeypatch.setattr(writer, "_pause_before_requeue", seen_pause)
    await writer.start()
    handling = asyncio.create_task(writer.handle(_msg("r1")))
    await asyncio.wait_for(waiting.wait(), 10)
    assert requeued == []
    if consumer_cancels:  # what stopping a consumer does to the handler it is in
        handling.cancel()
        with pytest.raises(asyncio.CancelledError):
            await handling
    await asyncio.wait_for(writer.aclose(), 10)
    assert [m["payload"]["recordId"] for m in requeued] == ["r1"]
    assert requeued[0]["payload"]["attempt"] == 1, "put back once, counted once"
