"""What is planned in the background holds connections of the pool that every request shares. On a store that ends none of it
the number that is out stays small, however many statements there are, and no kind of planning takes the room of another."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.exceptions.graph_db_exceptions import KnowledgeHubListingBusy
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

LIMIT = 0.01


class Store:
    """Answers at once, until it is ``stalled``: then a caller's statement ends with its limit, and one sent in the background
    is not answered before it is stalled no more."""

    def __init__(self) -> None:
        self.stalled: asyncio.Event | None = None
        self.out: list[str] = []

    async def execute_query(self, query: str, parameters: dict[str, Any] | None = None, txn_id: str | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
        if "queryJmx" in query:
            return [{"started": 1}]
        if self.stalled is None:
            return []
        if (kw.get("timeout") or 0) <= LIMIT:
            raise TimeoutError
        self.out.append(query)
        await self.stalled.wait()
        self.out.remove(query)
        return []


@pytest.fixture
def store() -> Store:
    return Store()


@pytest.fixture
def p(store: Store) -> Neo4jProvider:
    provider = object.__new__(Neo4jProvider)  # the run paths need no connection, only these two
    provider.client, provider.logger = store, MagicMock(spec=logging.Logger)
    return provider


async def check(p: Neo4jProvider, statement: int) -> bool:
    """One statement of an access check, under the check's limit."""
    try:
        await p._kh_run(f"RETURN 'check {statement}'", {}, None, timeout=LIMIT)
    except (KnowledgeHubListingBusy, TimeoutError):
        return False
    finally:
        await asyncio.sleep(0)  # what was begun behind it reaches the store
    return True


async def read(p: Neo4jProvider, statement: int) -> None:
    """One statement of a question about records, which its caller's limit ends."""
    with pytest.raises(TimeoutError):
        await p._run_or_plan_behind(f"RETURN 'read {statement}'", {}, timeout=LIMIT)
    await asyncio.sleep(0)


async def stall(p: Neo4jProvider, store: Store, checks: int) -> asyncio.Event:
    """The store stops answering after it knew ``checks`` statements of access checks."""
    for statement in range(checks):
        assert await check(p, statement)
    store.stalled = asyncio.Event()
    return store.stalled


def out(store: Store, kind: str) -> set[str]:
    return {query for query in store.out if kind in query}


async def test_only_so_many_plannings_of_access_checks_are_out(store: Store, p: Neo4jProvider, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also when each counts as hung and is planned again, and the list of them keeps its size all the while."""
    monkeypatch.setattr(Neo4jProvider, "_KH_BEHIND_EVERY_S", 0.0)
    monkeypatch.setattr(Neo4jProvider, "_KH_BEHIND_HUNG_S", 0.0)
    many = 3 * Neo4jProvider._KH_BEHIND_STATEMENTS
    await stall(p, store, many)
    for _ in range(3):
        for statement in range(many):
            assert not await check(p, statement)
            assert len(store.out) <= Neo4jProvider._KH_BEHIND_AT_ONCE
            assert len(p._kh_limited()) <= Neo4jProvider._KH_BEHIND_STATEMENTS
    assert len(store.out) == Neo4jProvider._KH_BEHIND_AT_ONCE


async def test_the_five_statements_of_a_check_are_planned_at_once_and_again_when_hung(store: Store, p: Neo4jProvider) -> None:
    """One refusal plans all it will need. Past a planning that may be on a dead connection each is planned once more."""
    await stall(p, store, 5)
    assert not await check(p, 4)
    assert (len(store.out), len(out(store, "check"))) == (5, 5)
    for entry in p._kh_limited().values():
        entry[2] -= Neo4jProvider._KH_BEHIND_HUNG_S
    assert not await check(p, 4)
    assert (len(store.out), len(out(store, "check"))) == (10, 5)


async def test_a_refused_statement_that_found_no_room_is_the_first_to_get_some(store: Store, p: Neo4jProvider) -> None:
    """Without waiting for the next turn of a statement that was planned."""
    ended = await stall(p, store, Neo4jProvider._KH_BEHIND_STATEMENTS)
    last = Neo4jProvider._KH_BEHIND_STATEMENTS - 1
    assert not await check(p, last)
    waiting = {f"RETURN 'check {n}'" for n in range(last + 1)} - {query[query.index("RETURN"):] for query in store.out}
    assert len(waiting) == Neo4jProvider._KH_BEHIND_STATEMENTS - Neo4jProvider._KH_BEHIND_AT_ONCE > 0
    assert not any(str(last) in query for query in waiting)
    ended.set()
    store.stalled = None
    for _ in range(5):
        await asyncio.sleep(0)
    store.stalled = asyncio.Event()
    assert not await check(p, last)
    assert {query[query.index("RETURN"):] for query in store.out} == waiting


@pytest.mark.parametrize("first", ["reads", "checks"])
async def test_reads_and_access_checks_do_not_take_each_others_room(store: Store, p: Neo4jProvider, first: str) -> None:
    """Whichever fills its room first on a store that does not answer. A check matters more: it is planned in full beside all
    the reads there may be."""
    await stall(p, store, Neo4jProvider._KH_BEHIND_STATEMENTS)

    async def reads() -> None:
        for statement in range(3 * Neo4jProvider._READS_BEHIND_AT_ONCE):
            await read(p, statement)

    async def checks() -> None:
        for statement in range(Neo4jProvider._KH_BEHIND_STATEMENTS):
            assert not await check(p, statement)

    for step in (reads, checks) if first == "reads" else (checks, reads):
        await step()
    assert len(out(store, "read")) == Neo4jProvider._READS_BEHIND_AT_ONCE
    assert len(out(store, "check")) == Neo4jProvider._KH_BEHIND_AT_ONCE
    assert len(store.out) == Neo4jProvider._READS_BEHIND_AT_ONCE + Neo4jProvider._KH_BEHIND_AT_ONCE


async def test_only_so_many_old_plans_are_renewed_at_once(store: Store, p: Neo4jProvider) -> None:
    """After hours in which nobody asked, every statement's plan is old at its next use. One that finds no room keeps its old
    plan and stays due, so a later use renews it, and an access check is planned beside them all."""
    listings = [f"RETURN 'listing {n}'" for n in range(20)]
    for query in listings:
        await p._kh_run(query, {}, None)
    ended = await stall(p, store, 1)
    old = time.monotonic() - 10 * Neo4jProvider._KH_PLAN_REFRESH_S
    for key, entry in p._kh_statements().items():
        if "listing" in entry[0]:
            entry[2] = old
            p._kh_renew_if_unkept(p._kh_statements()[key])
    await asyncio.sleep(0)
    assert len(store.out) == Neo4jProvider._KH_RENEWED_AT_ONCE
    due = [entry for entry in p._kh_statements().values() if entry[2] == old]
    assert len(due) == len(listings) - Neo4jProvider._KH_RENEWED_AT_ONCE
    assert not await check(p, 0)
    assert len(out(store, "check")) == 1

    ended.set()
    store.stalled = None
    for _ in range(5):
        await asyncio.sleep(0)
    for entry in due[:Neo4jProvider._KH_RENEWED_AT_ONCE]:
        p._kh_renew_if_unkept(entry)
    for _ in range(5):
        await asyncio.sleep(0)
    assert [entry[2] > old for entry in due[:Neo4jProvider._KH_RENEWED_AT_ONCE + 1]] == [True] * Neo4jProvider._KH_RENEWED_AT_ONCE + [False]
