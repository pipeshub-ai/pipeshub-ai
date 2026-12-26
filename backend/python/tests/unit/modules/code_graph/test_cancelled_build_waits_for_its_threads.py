"""Cancelling a build waits for the worker thread that is running a unit before the scratch store is closed and the disk claim freed.

``asyncio.to_thread`` does not stop the thread when its task is cancelled. The bounded build closes its scratch file (and frees its disk
claim and gc freeze) as it unwinds; the thread, still resolving, then used a store that was gone, and the accounting said the build had
ended while it still ran, so the next build admitted in the process could over-commit.
"""
from __future__ import annotations

import asyncio
import random
import threading
import time

import pytest

from app.modules.code_graph import bounded_build, symbol_store
from app.modules.code_graph import edge_builder as eb
from app.modules.code_graph.bounded_build import build_repo_edges
from app.modules.code_graph.build_budget import BuildBudget

from .conftest import GROUP_ID, ORG_ID, FakeGraphProvider
from .partition_worlds import GENERATORS, project


class _Plenty:
    def available(self) -> int:
        return 1 << 30


@pytest.mark.asyncio
async def test_cancelling_a_build_mid_unit_closes_the_store_only_after_the_thread_has_finished(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(bounded_build, "_MEMORY_PER_BLOCK", 1 << 30)       # the bounded path
    graph = FakeGraphProvider()
    await project(graph, GENERATORS["py"](random.Random(4242)))
    order: list[str] = []
    entered = threading.Event()
    real_resolve = eb._Builder.resolve_rest

    def slow_unit(self, work) -> None:
        entered.set()
        time.sleep(0.5)                      # a unit that is still resolving when the task is cancelled
        order.append("thread-finished")
        real_resolve(self, work)

    real_close = symbol_store.ScratchStore.close

    def close(self) -> None:
        order.append("store-closed")
        real_close(self)

    monkeypatch.setattr(eb._Builder, "resolve_rest", slow_unit)
    monkeypatch.setattr(symbol_store.ScratchStore, "close", close)
    task = asyncio.create_task(build_repo_edges(
        graph_provider=graph, org_id=ORG_ID, record_group_id=GROUP_ID, touched_record_ids=None, deleted_names=set(),
        facts_source=graph, budget=BuildBudget(source=_Plenty(), share=0.5, floor_bytes=1 << 20), directory=str(tmp_path)))
    await asyncio.to_thread(entered.wait, 30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert order[:2] == ["thread-finished", "store-closed"], order
    assert not [f for f in tmp_path.iterdir() if f.suffix == ".sqlite"], "the scratch file is gone"


@pytest.mark.asyncio
async def test_a_cancelled_call_waits_for_its_thread_and_a_failing_thread_is_not_lost() -> None:
    started, finished = threading.Event(), threading.Event()

    def work() -> int:
        started.set()
        time.sleep(0.3)
        finished.set()
        return 1

    task = asyncio.create_task(eb._off_loop(work))
    await asyncio.to_thread(started.wait, 30)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set(), "the cancellation went on while the thread still ran"

    def boom() -> None:
        raise ValueError("from the thread")

    with pytest.raises(ValueError, match="from the thread"):
        await eb._off_loop(boom)


@pytest.mark.asyncio
async def test_a_call_whose_work_task_is_cancelled_at_shutdown_still_waits_for_its_thread() -> None:
    """At shutdown the loop cancels every task, the call's own work task included: that task reads as done while its thread still runs."""
    started, finished = threading.Event(), threading.Event()

    def work() -> int:
        started.set()
        time.sleep(0.3)
        finished.set()
        return 1

    task = asyncio.create_task(eb._off_loop(work))
    await asyncio.to_thread(started.wait, 30)
    inner = next(t for t in asyncio.all_tasks() if t.get_name() == "code-graph-off-loop")
    inner.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set(), "the caller went on (and would close the scratch store) while the thread still ran"
