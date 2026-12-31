"""The rows warm-up (``app.modules.record_rows.warm``): the exact answer real calls send, per org on its own budget and
concurrently, again when the store server's start time changes (or at once after a failed answer), never a failure that
escapes, and a bounded wait at start."""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

import pytest

from app.modules.record_rows import warm
from tests.permissions.gen.proptest import random_world
from tests.support.eventually import until
from tests.support.log_capture import failure_line
from tests.support.record_rows_checks import ask
from tests.support.record_rows_world import RowsGraph

LOG = logging.getLogger("t")


class _WarmGraph(RowsGraph):
    """The rows stand-in plus the org and user lists the warm-up reads, and a store start time it can be told."""

    def __init__(self, *a: Any, **kw: Any) -> None:  # noqa: ANN401
        super().__init__(*a, **kw)
        self.started: object | None = 1
        self.client = self

    async def get_all_orgs(self, *, active: bool = False, raise_on_error: bool = False) -> list[dict]:
        return [{"_key": self.ns.org}]

    async def get_users(self, org_id: str, *, active: bool = True, raise_on_error: bool = False) -> list[dict]:
        return [{"_key": n["id"], "userId": n["props"]["userId"]} for n in self.graph["nodes"] if n["kind"] == "User"]

    async def server_started_at(self) -> object | None:
        return self.started

    async def warm_search_plans(self, org_id: str) -> None:
        await self._enter("warm_search_plans", org_id=org_id)


def _graph() -> _WarmGraph:
    return _WarmGraph(random_world(random.Random(1)))


def _fields(graph: RowsGraph) -> list[Any]:
    return [kw["fields"] for name, kw in graph.calls if name == "get_records_by_record_ids"]


async def test_each_org_sends_the_answer_a_real_call_sends_as_up_to_three_users() -> None:
    graph = _graph()
    await warm.RowsWarmup(graph, None, LOG).warm_once()
    listings = [kw for name, kw in graph.calls if name == "record_filter_readable"]
    assert len(listings) == warm.WARM_USERS  # one answer per warmed user (the world has more users)
    warmed = _fields(graph)
    assert warmed, "the projection was sent"
    graph.calls.clear()
    await ask(graph, "u0", {})  # a real default call
    assert {tuple(f) for f in _fields(graph)} == {tuple(f) for f in warmed}, "the same field list, so the same statement"


async def test_the_search_plans_are_warmed_first_even_for_an_org_without_users() -> None:
    graph = _graph()
    await warm.RowsWarmup(graph, None, LOG).warm_once()
    names = [name for name, _ in graph.calls]
    assert names[0] == "warm_search_plans" and names.count("warm_search_plans") == 1
    assert graph.calls[0][1]["org_id"] == graph.ns.org

    class NoUsers(_WarmGraph):
        async def get_users(self, *_: object, **__: object) -> list[dict]:
            return []

    empty = NoUsers(random_world(random.Random(1)))
    await warm.RowsWarmup(empty, None, LOG).warm_once()
    assert [name for name, _ in empty.calls] == ["warm_search_plans"]


async def test_a_failed_search_plan_is_logged_and_the_answers_are_still_warmed(caplog: pytest.LogCaptureFixture) -> None:
    graph = _WarmGraph(random_world(random.Random(1)), faults=("warm_search_plans",))
    with caplog.at_level(logging.WARNING):
        await warm.RowsWarmup(graph, None, LOG).warm_once()
    assert len([name for name, _ in graph.calls if name == "record_filter_readable"]) == warm.WARM_USERS
    fields = failure_line(caplog.records, "graph.provider.step_failed", "unavailable", logging.WARNING)
    assert (fields.get("op"), fields.get("step")) == ("rows_warmup", "search_plans")


async def test_every_rows_request_reads_the_same_field_list_as_the_warm_up() -> None:
    """One projection statement per store, so the statement the warm-up plans is the one every request runs, whatever its
    columns, sort, groups or filters."""
    graph = _graph()
    await warm.RowsWarmup(graph, None, LOG).warm_once()
    warmed = {tuple(f) for f in _fields(graph)}
    assert len(warmed) == 1
    for body in ({"columns": ["recordName"]}, {"columns": ["sizeInBytes", "origin"], "sort": {"column": "createdAt", "order": "asc"}},
                 {"columns": ["webUrl"], "groupBy": ["mimeType", "month(createdAt)"]}, {"filters": {"mimeTypes": ["text/plain"]}}):
        graph.calls.clear()
        await ask(graph, "u0", body)
        assert {tuple(f) for f in _fields(graph)} == warmed, body


class _Orgs(_WarmGraph):
    names: tuple[str, ...] = ()

    async def get_all_orgs(self, **_: object) -> list[dict]:
        return [{"_key": o} for o in self.names]


async def test_orgs_are_warmed_side_by_side(monkeypatch: pytest.MonkeyPatch) -> None:
    running: list[int] = [0]
    peak: list[int] = [0]
    done: list[str] = []

    async def warm_org(self: warm.RowsWarmup, org_id: str) -> None:
        running[0] += 1
        peak[0] = max(peak[0], running[0])
        await asyncio.sleep(0.05)  # every org's turn to start comes before any org ends, unless they run one at a time
        running[0] -= 1
        done.append(org_id)

    monkeypatch.setattr(warm.RowsWarmup, "_warm_org", warm_org)
    graph = _Orgs(random_world(random.Random(1)))
    graph.names = ("a", "b", "c", "d", "e", "f")
    await warm.RowsWarmup(graph, None, LOG).warm_once()
    assert sorted(done) == ["a", "b", "c", "d", "e", "f"]
    assert peak[0] == warm.ORG_CONCURRENCY > 1, "orgs run side by side, never one at a time, at most ORG_CONCURRENCY at once"


async def test_each_org_has_its_own_budget(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(warm, "ORG_BUDGET_SECONDS", 0.3)
    done: list[str] = []

    async def warm_org(self: warm.RowsWarmup, org_id: str) -> None:
        await asyncio.sleep(5 if org_id == "slow" else 0.2)
        done.append(org_id)

    monkeypatch.setattr(warm.RowsWarmup, "_warm_org", warm_org)
    graph = _Orgs(random_world(random.Random(1)))
    graph.names = ("slow", "a")
    with caplog.at_level(logging.WARNING):
        await warm.RowsWarmup(graph, None, LOG).warm_once()
    assert done == ["a"], "a slow org does not take another's budget"
    fields = failure_line(caplog.records, "graph.provider.step_failed", "timeout", logging.WARNING)
    assert fields.get("op") == "rows_warmup"


async def test_a_hung_org_list_ends_the_run_on_the_budget(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """The org list is bounded like each org: a store that takes the read and never answers ends the run with a WARNING,
    so the monitor goes back to watching for the next restart."""
    monkeypatch.setattr(warm, "ORG_BUDGET_SECONDS", 0.05)
    hung = asyncio.Event()

    class Hung(_WarmGraph):
        async def get_all_orgs(self, **_: object) -> list[dict]:
            await hung.wait()
            return []

    warmup = warm.RowsWarmup(Hung(random_world(random.Random(1))), None, LOG)
    with caplog.at_level(logging.WARNING):
        await warmup.warm_once()
    assert warmup.runs == 1 and not warmup.running and warmup.first_done.is_set()
    fields = failure_line(caplog.records, "graph.provider.step_failed", "timeout", logging.WARNING)
    assert fields.get("op") == "rows_warmup"


async def test_a_failure_never_escapes_and_ends_the_run(caplog: pytest.LogCaptureFixture) -> None:
    class Down(_WarmGraph):
        async def get_all_orgs(self, **_: object) -> list[dict]:
            raise ConnectionError("store down")

    warmup = warm.RowsWarmup(Down(random_world(random.Random(1))), None, LOG)
    with caplog.at_level(logging.WARNING):
        await warmup.warm_once()
    assert warmup.first_done.is_set() and not warmup.running and warmup.runs == 1
    fields = failure_line(caplog.records, "graph.provider.step_failed", "unavailable", logging.WARNING, "store down")
    assert fields.get("op") == "rows_warmup"


async def test_a_new_server_start_time_warms_again_and_a_failed_answer_asks_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(warm, "CHECK_SECONDS", 30.0)  # only a wake-up can make it read the start time in this test
    graph = _graph()
    task = await warm.start_rows_warmup(graph, None, LOG)
    try:
        warmup = warm.RowsWarmup.current
        assert warmup is not None and warmup.runs == 1
        warm.suspect_restart()  # same start time: nothing to warm
        await asyncio.sleep(0.2)
        assert warmup.runs == 1
        graph.started = None  # the server is down: no answer is no restart
        warm.suspect_restart()
        await asyncio.sleep(0.2)
        assert warmup.runs == 1
        graph.started = 2  # back, with a new start time
        warm.suspect_restart()
        assert await until(lambda: warmup.runs == 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert warm.RowsWarmup.current is None and not warm.warming()


async def test_warming_is_true_only_while_a_run_is_going(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = asyncio.Event()
    seen: list[bool] = []

    async def warm_org(self: warm.RowsWarmup, org_id: str) -> None:
        seen.append(warm.warming())
        await gate.wait()

    monkeypatch.setattr(warm.RowsWarmup, "_warm_org", warm_org)
    monkeypatch.setattr(warm, "READY_WAIT_SECONDS", 0.1)
    task = await warm.start_rows_warmup(_graph(), None, LOG)
    try:
        # start_rows_warmup came back while its first run is still held at the gate: the start-up wait is bounded
        assert not task.done() and not warm.RowsWarmup.current.first_done.is_set()
        assert await until(lambda: seen == [True])
        assert warm.warming()
        gate.set()
        assert await until(lambda: not warm.warming())
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_only_a_warm_up_after_a_seen_restart_holds_rows_calls_and_never_for_longer_than_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(warm, "CHECK_SECONDS", 30.0)
    gate = asyncio.Event()
    holding: list[bool] = []

    async def warm_org(self: warm.RowsWarmup, org_id: str) -> None:
        holding.append(warm.holding())
        if self.runs >= 1:
            await gate.wait()

    monkeypatch.setattr(warm.RowsWarmup, "_warm_org", warm_org)
    graph = _graph()
    task = await warm.start_rows_warmup(graph, None, LOG)
    try:
        assert holding == [False], "the start-up warm-up holds nothing"
        graph.started = 2
        warm.suspect_restart()
        assert await until(lambda: holding == [False, True])
        assert warm.holding()
        monkeypatch.setattr(warm, "HOLD_LIMIT_SECONDS", 0.0)
        assert not warm.holding(), "a warm-up that runs past the limit stops holding calls"
        monkeypatch.setattr(warm, "HOLD_LIMIT_SECONDS", 300.0)
        gate.set()
        assert await until(lambda: not warm.holding() and not warm.warming())
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_start_up_cancelled_while_it_waits_leaves_no_warm_up_running(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = asyncio.Event()

    async def warm_org(self: warm.RowsWarmup, org_id: str) -> None:
        await gate.wait()

    monkeypatch.setattr(warm.RowsWarmup, "_warm_org", warm_org)
    monkeypatch.setattr(warm, "READY_WAIT_SECONDS", 30.0)
    starter = asyncio.create_task(warm.start_rows_warmup(_graph(), None, LOG))
    assert await until(warm.warming)
    keeper = next(t for t in asyncio.all_tasks() if t.get_name() == "rows-warmup")
    starter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starter
    assert keeper.done(), "nothing holds the keeper's task once start-up is cancelled, so it must not outlive it"
    assert warm.RowsWarmup.current is None and not warm.warming()


async def test_a_first_start_time_after_a_failed_read_is_a_baseline_not_a_restart(monkeypatch: pytest.MonkeyPatch) -> None:
    """The start-up read failed (no baseline): the first start time read later is not a restart, so no rows call is held;
    the warm-up runs again in the background, as the one at start may not have reached the store."""
    monkeypatch.setattr(warm, "CHECK_SECONDS", 30.0)
    holding: list[bool] = []

    async def warm_org(self: warm.RowsWarmup, org_id: str) -> None:
        holding.append(warm.holding())

    monkeypatch.setattr(warm.RowsWarmup, "_warm_org", warm_org)
    graph = _graph()
    graph.started = None
    task = await warm.start_rows_warmup(graph, None, LOG)
    try:
        warmup = warm.RowsWarmup.current
        assert warmup is not None and warmup.runs == 1
        graph.started = 1
        warm.suspect_restart()
        assert await until(lambda: warmup.runs == 2)
        assert holding == [False, False], "a baseline holds nothing"
        graph.started = 2
        warm.suspect_restart()
        assert await until(lambda: warmup.runs == 3)
        assert holding == [False, False, True], "a change from the baseline is a restart"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
