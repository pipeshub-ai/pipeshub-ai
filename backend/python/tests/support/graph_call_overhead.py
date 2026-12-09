"""Graph call metrics in tests: an isolated binding, and the CPU the metrics cost per call on a real client.

``clean_graph_metrics`` gives a test an empty registry and no record or call bound, whatever an earlier test of the worker left in its
context (a ``begin_record`` without its ``end_record``), and restores that context after. ``measure_overhead`` runs 32 records at
once against a provider and returns, per interleaved block pair, the process CPU per call with the metrics on and off.
"""
from __future__ import annotations

import asyncio
import gc
import os
import statistics
import time
from typing import TYPE_CHECKING

import pytest

from app.utils import graph_call_metrics as gcm

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

RECORDS_AT_ONCE = 32
WARM_BLOCKS = 3


@pytest.fixture
def clean_graph_metrics(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("GRAPH_CALL_METRICS", raising=False)
    monkeypatch.delenv("GRAPH_CALL_METRICS_SINK", raising=False)
    counters, call = gcm._COUNTERS.set(None), gcm._CALL.set(None)
    gcm.reset()
    try:
        yield
    finally:
        gcm.reset()
        gcm._CALL.reset(call)
        gcm._COUNTERS.reset(counters)


async def measure_overhead(
    one_call: Callable[[], Awaitable[object]], record_id: str, *, pairs: int, per_record: int = 20,
) -> list[tuple[float, float]]:
    """``[(on_us, off_us), ...]``: CPU microseconds per call of ``RECORDS_AT_ONCE`` records each making ``per_record`` calls,
    metrics on and off in interleaved blocks, the order alternating pair by pair so a drift of the host moves both."""

    async def record_job() -> None:
        gcm.bind_counters(gcm.RecordGraphCounters(record_id))  # this task's own context
        for _ in range(per_record):
            await one_call()

    async def block() -> float:
        started = time.process_time()
        await asyncio.gather(*(asyncio.create_task(record_job()) for _ in range(RECORDS_AT_ONCE)))
        return (time.process_time() - started) / (RECORDS_AT_ONCE * per_record) * 1e6

    async def block_with(metrics_on: bool) -> float:
        if metrics_on:
            os.environ.pop("GRAPH_CALL_METRICS", None)
        else:
            os.environ["GRAPH_CALL_METRICS"] = "off"
        return await block()

    previous = os.environ.pop("GRAPH_CALL_METRICS", None)
    # A full collection rescans every object alive since import (about 300k in this process), 150-200 ms on a small runner. It lands
    # in whichever block crosses the threshold and moves that block by hundreds of microseconds per call, so it is moved out of
    # the measured heap. The garbage the calls make is still collected inside the blocks.
    gc.collect()
    gc.freeze()
    try:
        for _ in range(WARM_BLOCKS):  # the pool, the statement-name cache, and a JIT-compiling server warm up before anything is kept
            await block_with(True)
            await block_with(False)
        pairs_out: list[tuple[float, float]] = []
        for index in range(pairs):
            # Alternate which side runs first, so a drift of the host or the server within a pair falls on each side equally.
            if index % 2 == 0:
                on = await block_with(True)
                off = await block_with(False)
            else:
                off = await block_with(False)
                on = await block_with(True)
            pairs_out.append((on, off))
        return pairs_out
    finally:
        gc.unfreeze()
        os.environ.pop("GRAPH_CALL_METRICS", None)
        if previous is not None:
            os.environ["GRAPH_CALL_METRICS"] = previous


def median_overhead(pairs: list[tuple[float, float]]) -> tuple[float, float, float]:
    """(median on, median off, difference) over every block, in microseconds per call."""
    on = statistics.median(p[0] for p in pairs)
    off = statistics.median(p[1] for p in pairs)
    return on, off, on - off
