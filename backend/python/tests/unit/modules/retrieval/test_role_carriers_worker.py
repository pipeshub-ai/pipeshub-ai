"""The role-carrier backfill worker (``role_carriers.py``) stays alive for as long as a connector is queued: a worker
that died, was cancelled or belongs to another loop is replaced by the next query, a connector it had popped goes
back to the queue however it stopped, and a connector another process pages is left to it for a while.
Pure Python: the store is a stub whose pages the test controls."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from app.modules.retrieval.record_query import role_carriers
from app.modules.retrieval.record_query.role_carriers import (
    known_role_carriers,
    stop_role_carrier_backfills,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

KEY = ("org", "gm")
_Work = role_carriers._Backfills  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(autouse=True)
async def _fresh_worker(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Work]:
    monkeypatch.setattr(role_carriers, "_backfills", role_carriers._Backfills())  # pyright: ignore[reportPrivateUsage]
    monkeypatch.setattr(role_carriers, "PAGE_PAUSE_SECONDS", 0.0)
    yield role_carriers._backfills  # pyright: ignore[reportPrivateUsage]
    worker = role_carriers._backfills.worker  # pyright: ignore[reportPrivateUsage]
    if worker is not None and not worker.done():
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await worker


class _Graph:
    """Pending until ``pages`` pages are read; ``outcomes`` replaces what the store answers for the next pages."""

    def __init__(self, pages: int = 1, outcomes: list[Any] | None = None) -> None:
        self.pages = pages
        self.outcomes = list(outcomes or [])
        self.calls = 0

    async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict[str, frozenset[str] | None]:
        return {a: None if self.pages > 0 else frozenset() for a in app_ids}

    async def backfill_role_carriers(self, org_id: str, app_id: str, *, limit: int = 500) -> bool | None:
        self.calls += 1
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome is not None and not isinstance(outcome, bool):
                await outcome()
                return False
            return outcome
        self.pages -= 1
        return self.pages <= 0


async def _drained(work: _Work) -> None:
    worker = work.worker
    if worker is not None:
        await asyncio.wait_for(asyncio.shield(worker), 2)


async def test_a_dead_worker_is_replaced_even_when_the_connector_is_already_queued(_fresh_worker: _Work) -> None:
    work = _fresh_worker
    graph = _Graph(pages=1)

    dead = asyncio.get_running_loop().create_task(asyncio.sleep(60))
    dead.cancel()  # the task a shutdown or a stray cancel() left
    await asyncio.wait({dead})
    work.worker, work.queue[KEY] = dead, graph  # a queue the dead worker stranded
    await known_role_carriers(graph, "org", ["gm"])
    assert work.worker is not dead
    await _drained(work)
    assert graph.calls == 1 and not work.queue


async def test_a_cancelled_worker_puts_the_connector_it_was_paging_back_and_the_next_query_resumes(
    _fresh_worker: _Work,
) -> None:
    work = _fresh_worker
    inside, release = asyncio.Event(), asyncio.Event()

    async def _page() -> None:
        inside.set()
        await release.wait()

    graph = _Graph(pages=1, outcomes=[_page])
    await known_role_carriers(graph, "org", ["gm"])
    await asyncio.wait_for(inside.wait(), 2)
    assert not work.queue  # popped: this page is in flight
    work.worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work.worker
    assert list(work.queue) == [KEY]  # not stranded by the cancellation
    await known_role_carriers(graph, "org", ["gm"])
    await _drained(work)
    assert graph.calls == 2 and not work.queue


class _Stop(BaseException):
    pass


async def test_an_exit_that_is_not_an_exception_requeues_the_connector_too(_fresh_worker: _Work) -> None:
    work = _fresh_worker
    graph = _Graph(pages=1, outcomes=[_Stop()])
    await known_role_carriers(graph, "org", ["gm"])
    with pytest.raises(_Stop):
        await asyncio.wait_for(asyncio.shield(work.worker), 2)
    assert list(work.queue) == [KEY]
    await known_role_carriers(graph, "org", ["gm"])  # the worker is dead: a new one serves the queue
    await _drained(work)
    assert graph.calls == 2 and not work.queue


async def test_a_worker_on_another_loop_is_stopped_there_and_replaced_on_this_one(_fresh_worker: _Work) -> None:
    work = _fresh_worker
    other = asyncio.new_event_loop()
    foreign = MagicMock(spec=asyncio.Task)
    foreign.done.return_value = False
    foreign.get_loop.return_value = other
    cancelled: list[Any] = []
    other.call_soon_threadsafe = lambda fn, *a: cancelled.append(fn)  # type: ignore[method-assign]
    work.worker = foreign
    try:
        graph = _Graph(pages=1)
        await known_role_carriers(graph, "org", ["gm"])
        assert work.worker is not foreign and work.worker.get_loop() is asyncio.get_running_loop()
        assert cancelled == [foreign.cancel]
        await _drained(work)
        assert graph.calls == 1
    finally:
        other.close()


async def test_a_worker_whose_loop_is_closed_is_replaced(_fresh_worker: _Work) -> None:
    work = _fresh_worker
    other = asyncio.new_event_loop()
    other.close()
    foreign = MagicMock(spec=asyncio.Task)
    foreign.done.return_value = False
    foreign.get_loop.return_value = other
    work.worker = foreign
    graph = _Graph(pages=1)
    await known_role_carriers(graph, "org", ["gm"])
    assert work.worker is not foreign
    await _drained(work)
    foreign.cancel.assert_not_called()
    assert graph.calls == 1


async def test_the_apps_shutdown_stops_the_worker_and_keeps_what_was_queued(_fresh_worker: _Work) -> None:
    work = _fresh_worker
    inside, release = asyncio.Event(), asyncio.Event()

    async def _page() -> None:
        inside.set()
        await release.wait()

    graph = _Graph(pages=1, outcomes=[_page])
    await known_role_carriers(graph, "org", ["gm"])
    await asyncio.wait_for(inside.wait(), 2)
    worker = work.worker
    await stop_role_carrier_backfills()
    assert worker.done() and list(work.queue) == [KEY]
    await stop_role_carrier_backfills()  # nothing running: nothing to do


async def test_a_connector_another_process_pages_is_not_asked_about_by_every_query(
    monkeypatch: pytest.MonkeyPatch, _fresh_worker: _Work,
) -> None:
    work = _fresh_worker
    graph = _Graph(pages=1, outcomes=[None])
    await known_role_carriers(graph, "org", ["gm"])
    await _drained(work)
    assert graph.calls == 1 and not work.queue
    for _ in range(3):  # held elsewhere: queries meeting it queue nothing for a while
        await known_role_carriers(graph, "org", ["gm"])
    assert graph.calls == 1 and not work.queue
    monkeypatch.setattr(role_carriers, "HELD_ELSEWHERE_RETRY_SECONDS", 0.0)
    work.retry_at.clear()  # the wait is over
    await known_role_carriers(graph, "org", ["gm"])
    await _drained(work)
    assert graph.calls == 2 and not work.queue


@pytest.mark.parametrize("ends", [ConnectionError("store down"), asyncio.CancelledError()], ids=["the read fails", "the question is cancelled"])
async def test_what_a_waiting_question_leaves_unread_is_queued_however_its_wait_ends(_fresh_worker: _Work, ends: BaseException) -> None:
    """One connector was paged to its end while the question waited, so what is stored is read again. That read ended, and the
    connector the wait did not finish was left to nobody."""
    ready = frozenset({"TICKET:ASSIGNED_TO"})

    class _Several(_Graph):
        async def get_role_carriers(self, org_id: str, app_ids: list[str]) -> dict[str, frozenset[str] | None]:
            if self.calls:
                raise ends
            return {"gm": None, "jira": None, "linear": ready}

        async def backfill_role_carriers(self, org_id: str, app_id: str, *, limit: int = 500) -> bool | None:
            self.calls += 1
            await asyncio.sleep(0.001)
            return app_id == "jira"

    asked = known_role_carriers(_Several(), "org", ["gm", "jira", "linear"], wait_seconds=0.03)
    if isinstance(ends, asyncio.CancelledError):
        with pytest.raises(asyncio.CancelledError):
            await asked
    else:
        assert await asked == {"linear": ready}
    assert set(_fresh_worker.queue) == {("org", "gm"), ("org", "jira")}
