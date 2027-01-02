"""The reads of a question about records, on a Neo4j that has no plan for them and a machine that takes longer to make one
than the question has time: the statement is planned behind the caller, with invented values, so a later question is
answered. A caller never waits for that."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest
from neo4j.exceptions import ClientError

from app.modules.retrieval.record_query.folded import RowFields
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils.db_query_log import (
    _first_outside,
    query_ended,
    slow_queries_untold,
)
from app.utils.logger import log_record_fields
from tests.support.eventually import until
from tests.support.log_capture import failure_line
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

ORG, ID = "org-of-the-caller", "id-of-the-caller"
READS: dict[str, Callable[[Neo4jProvider, dict[str, Any]], Awaitable[Any]]] = {
    "people": lambda p, _: p.get_person_nodes(ORG, [ID]),
    # The accounts of the people a people attribute is asked about, and of the values an answer names.
    "accounts": lambda p, _: p.get_connector_accounts(ORG, ID, node_ids=[ID], source_ids=[ID]),
    # The people whose address a people attribute stores.
    "addresses": lambda p, _: p.find_nodes_by_emails(ORG, [ID]),
    "rows": lambda p, limit: p.get_record_query_rows(ORG, admitted=SimpleNamespace(ids=[ID], check_org=lambda _: None), pushdown={}, **limit),
    "counts": lambda p, limit: p.count_record_query_rows(
        ORG, admitted=SimpleNamespace(ids=[ID], check_org=lambda _: None), pushdown={}, fields=RowFields((("recordType", "recordType"),)), **limit),
    "candidates": lambda p, limit: p.get_record_query_candidates(ORG, connector_ids=[ID], pushdown={}, **limit),
    "a walk": lambda p, limit: p._record_query_walk(ORG, {"walk": {
        "ids": [ID], "depth": 1, "link_relations": [], "record_types": [], "relations": ["PARENT_CHILD"]}}, 10, limit.get("timeout_seconds")),
}


# Asks for the records not classified yet as well, which are found by an index named in the statement.
UNDECIDED: Any = {"organizations": [[ID]]}


class Store:
    """Without a plan for a statement a run of it ends with its limit, and keeps none; a run under a long limit keeps one."""

    def __init__(self) -> None:
        self.plans: set[str] = set()
        self.behind: list[dict[str, Any]] = []
        self.down = False
        # While it is there, no run under a long limit ends before it is set.
        self.stall: asyncio.Event | None = None

    async def execute_query(self, query: str, parameters: dict[str, Any] | None = None, txn_id: str | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
        if kw.get("timeout") == Neo4jProvider._KH_BEHIND_PLAN_S:
            self.behind.append(parameters)
            assert kw["may_rebuild"] is False
            if self.stall is not None:
                await self.stall.wait()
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


async def cut_off(p: Neo4jProvider, statement: int) -> None:
    """A run of one of many statements that its caller's limit ends."""
    with pytest.raises(TimeoutError):
        await p._run_or_plan_behind(f"RETURN {statement}", {}, timeout=0)
    await asyncio.sleep(0)  # what was begun behind it reaches the store


async def behind_ended(p: Neo4jProvider) -> None:
    await settle(asyncio.gather(*(task for _, task in vars(p).get("_reads_behind", {}).values())))


@pytest.mark.parametrize(("read", "how"), [
    ("people", "the caller gives up"), ("accounts", "the caller gives up"), ("addresses", "the caller gives up"), *((read, how) for read in ("rows", "candidates", "a walk")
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


class WithoutTheIndex(Store):
    """Has no index of the name the statement asks for: ``refuses`` as a server set to refuse such a hint does, or answers
    with a notification, as one does by default. A plan of either statement is made only under a long limit."""

    def __init__(self, *, refuses: bool) -> None:
        super().__init__()
        self.refuses = refuses

    async def execute_query(self, query: str, parameters: dict[str, Any] | None = None, txn_id: str | None = None,
                            notices: list[str] | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
        if "USING INDEX" not in query:
            return await super().execute_query(query, parameters, txn_id, **kw)
        if self.refuses:
            raise ClientError._hydrate_neo4j(code="Neo.ClientError.Schema.IndexNotFound", message="no such index")
        rows = await super().execute_query(query, parameters, txn_id, **kw)
        if notices is not None:
            notices.append("Neo.ClientNotification.Schema.HintedIndexNotFound")
        return rows


HINTED: dict[str, Callable[[Neo4jProvider, dict[str, Any]], Awaitable[Any]]] = {
    "candidates": lambda p, limit: p.get_record_query_candidates(ORG, connector_ids=[ID], pushdown=UNDECIDED, **limit), "counts": READS["counts"]}


@pytest.mark.parametrize("read", HINTED)
@pytest.mark.parametrize("refuses", [True, False])
async def test_without_the_index_the_statement_that_was_cut_off_is_the_one_planned(refuses: bool, read: str) -> None:
    store = WithoutTheIndex(refuses=refuses)
    p = provider(store)
    p._index_online, p._hint_indexes_missing = set(), set()

    async def asked() -> bool:
        try:
            await HINTED[read](p, {"timeout_seconds": 0.05})
        except TimeoutError:
            return False
        return True

    # The hinted statement first, where the server plans it at all, then the one without the hint.
    for _ in range(1 if refuses else 2):
        assert not await asked()
        await behind_ended(p)
    assert await asked()
    assert len(store.behind) == (1 if refuses else 2)


@pytest.mark.parametrize("refuses", [True, False])
@pytest.mark.parametrize("read", ["get_record_query_candidates", "count_record_query_rows"])
async def test_a_statement_with_a_hint_is_logged_under_the_read_that_sent_it(read: str, refuses: bool) -> None:
    callers: list[str] = []

    class Named(WithoutTheIndex):
        async def execute_query(self, query: str, *args: Any, **kw: Any) -> list[dict]:  # noqa: ANN401
            frame = _first_outside(sys._getframe(), (__name__,))
            callers.append(frame.f_code.co_name if frame else "unknown")
            self.plans.add(query)
            return await super().execute_query(query, *args, **kw)

    p = provider(Named(refuses=refuses))
    p._index_online, p._hint_indexes_missing = set(), set()
    if read == "count_record_query_rows":
        await READS["counts"](p, {"timeout_seconds": 1})
    else:
        await p.get_record_query_candidates(ORG, connector_ids=[ID], pushdown=UNDECIDED, timeout_seconds=1)
    assert callers == [read] * 2  # with the hint, then without it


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


async def test_however_many_statements_are_cut_off_only_a_few_runs_are_behind_them() -> None:
    """More statements than are remembered, cut off again and again by a store that ends none of the runs: those take
    connections that every other request needs. Once they end the next statement cut off is planned."""
    store = Store()
    store.stall = asyncio.Event()
    p = provider(store)
    for _ in range(3):
        for statement in range(2 * Neo4jProvider._READS_BEHIND):
            await cut_off(p, statement)
    assert len(store.behind) == Neo4jProvider._READS_BEHIND_AT_ONCE < Neo4jProvider._READS_BEHIND
    store.stall.set()
    assert await until(lambda: len(store.plans) == Neo4jProvider._READS_BEHIND_AT_ONCE)
    # One that found no room is not made to wait for its next turn.
    last = 2 * Neo4jProvider._READS_BEHIND - 1
    await cut_off(p, last)
    assert await until(lambda: f"RETURN {last}" in store.plans)


async def test_a_statement_whose_run_is_out_is_not_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    """Others that are cut off meanwhile push out only what has ended: forgotten, it would be run a second time beside
    the first."""
    monkeypatch.setattr(Neo4jProvider, "_READS_BEHIND", 2)
    store = Store()
    store.stall = asyncio.Event()
    p = provider(store)
    await cut_off(p, 0)
    store.stall = None
    for statement in range(1, 6):
        await cut_off(p, statement)
    began = len(store.behind)
    await cut_off(p, 0)
    assert (began, len(store.behind)) == (6, 6)
    assert len(vars(p)["_reads_behind"]) == 2


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("untold", [False, True])
async def test_the_run_behind_keeps_the_rule_of_its_caller_about_durations(
    caplog: pytest.LogCaptureFixture, untold: bool, fails: bool,
) -> None:
    """Read from the log's own record: of a caller whose work must not say how long it took, the run behind it does not say
    it either. A failure is recorded all the same, and every other caller's run says how long it took."""
    client = logging.getLogger("a client of the store")

    class Recorded(Store):
        async def execute_query(self, query: str, parameters: dict[str, Any] | None = None, txn_id: str | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
            if kw.get("timeout") != Neo4jProvider._KH_BEHIND_PLAN_S:
                raise TimeoutError
            query_ended(client, "neo4j", "execute_query", time.perf_counter() - 60, ConnectionError("gone") if fails else None,
                        describe=lambda _: (None, "unavailable", {}, True), skip=())
            return []

    p = provider(Recorded())
    caplog.set_level(logging.WARNING)
    with slow_queries_untold() if untold else contextlib.nullcontext(), pytest.raises(TimeoutError):
        await p.get_person_nodes(ORG, [ID])
    await behind_ended(p)
    said = {r.getMessage(): log_record_fields(r) for r in caplog.records if r.name == client.name}
    assert set(said) == ({"db.query.failed"} if fails else set() if untold else {"db.query.slow"})
    assert all(("duration_ms" in fields) is not untold for fields in said.values())
