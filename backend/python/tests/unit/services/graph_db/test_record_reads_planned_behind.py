"""The reads of a question about records, on a Neo4j that has no plan for them and a machine that takes longer to make one
than the question has time: the statement is planned behind the caller, with invented values, so a later question is
answered. A caller never waits for that."""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.log_capture import failure_line
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

ORG, ID = "org-of-the-caller", "id-of-the-caller"
READS: dict[str, Callable[[Neo4jProvider, dict[str, Any]], Awaitable[Any]]] = {
    "people": lambda p, _: p.get_person_nodes(ORG, [ID]),
    "rows": lambda p, limit: p.get_record_query_rows(ORG, admitted=SimpleNamespace(ids=[ID], check_org=lambda _: None), pushdown={}, **limit),
    "candidates": lambda p, limit: p.get_record_query_candidates(ORG, connector_ids=[ID], pushdown={}, **limit),
    "a walk": lambda p, limit: p._record_query_walk(ORG, {"walk": {
        "ids": [ID], "depth": 1, "link_relations": [], "record_types": [], "relations": ["PARENT_CHILD"]}}, 10, limit.get("timeout_seconds")),
}


class Store:
    """Without a plan for a statement a run of it ends with its limit, and keeps none; a run under a long limit keeps one."""

    def __init__(self) -> None:
        self.plans: set[str] = set()
        self.behind: list[dict[str, Any]] = []
        self.down = False

    async def execute_query(self, query: str, parameters: dict[str, Any] | None = None, txn_id: str | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
        if kw.get("timeout") == Neo4jProvider._KH_BEHIND_PLAN_S:
            self.behind.append(parameters)
            assert kw["may_rebuild"] is False
            if self.down:
                raise ConnectionError(f"no store for {ID}")
            self.plans.add(query)
            return []
        if query not in self.plans:
            await asyncio.sleep(kw.get("timeout", 10_000))
            raise TimeoutError
        return []


def provider(store: Store) -> Neo4jProvider:
    p = object.__new__(Neo4jProvider)  # the reads need no connection, only these two
    p.client, p.logger = store, MagicMock(spec=logging.Logger)
    return p


async def answered(p: Neo4jProvider, read: str, how: str) -> bool:
    """Whether the read gives an answer within a caller's time, which ends in the store or when the caller gives up."""
    try:
        async with asyncio.timeout(0.05 if how == "the caller gives up" else 5):
            await READS[read](p, {"timeout_seconds": 0.05} if how == "the store ends it" else {})
    except TimeoutError:
        return False
    return True


async def behind_ended(p: Neo4jProvider) -> None:
    await settle(asyncio.gather(*(task for _, task in vars(p).get("_reads_behind", {}).values())))


@pytest.mark.parametrize(("read", "how"), [
    ("people", "the caller gives up"), *((read, how) for read in ("rows", "candidates", "a walk")
                                         for how in ("the caller gives up", "the store ends it"))])
async def test_the_next_question_finds_the_plan(read: str, how: str) -> None:
    store = Store()
    p = provider(store)
    assert not await answered(p, read, how)
    await behind_ended(p)
    assert await answered(p, read, how)
    # Planned once, about nobody, and with lists and texts of the sizes the plan was asked for with.
    (asked,) = store.behind
    assert ORG not in str(asked) and ID not in str(asked)
    assert "-" * len(ORG) in str(asked) and "-" * len(ID) in str(asked)


async def test_an_answer_plans_nothing_behind_it() -> None:
    store = Store()
    p = provider(store)
    assert not await answered(p, "rows", "the store ends it")
    await behind_ended(p)
    assert [await answered(p, "rows", "the store ends it") for _ in range(3)] == [True] * 3
    assert len(store.behind) == 1


async def test_a_store_that_is_down_is_not_asked_over_and_over(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Every question fails as before, one planning in ten seconds goes out behind them all, and its failure is one line
    without the store's words."""
    store = Store()
    store.down = True
    p = provider(store)
    p.logger = logging.getLogger("a store that is down")
    for _ in range(5):
        assert not await answered(p, "rows", "the store ends it")
        await behind_ended(p)
    assert len(store.behind) == 1
    failure_line(caplog.records, "graph.provider.step_failed", "unavailable", logging.WARNING, ID)
    now = time.monotonic() + Neo4jProvider._KH_BEHIND_EVERY_S
    monkeypatch.setattr("app.services.graph_db.neo4j.neo4j_provider.time", MagicMock(monotonic=lambda: now))
    store.down = False
    assert not await answered(p, "rows", "the store ends it")
    await behind_ended(p)
    assert await answered(p, "rows", "the store ends it")


async def test_only_so_many_statements_are_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Neo4jProvider, "_READS_BEHIND", 2)
    p = provider(Store())
    for read in READS:
        await answered(p, read, "the caller gives up")
    assert len(vars(p)["_reads_behind"]) == 2
