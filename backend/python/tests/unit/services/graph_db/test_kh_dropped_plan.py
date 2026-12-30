"""A running Neo4j can drop a cached plan (a full cache, a new index) without a restart.

A plan neither made nor used for ``_KH_SERVER_CHECK_S`` is confirmed by one ``EXPLAIN`` before the reads that need it, so
requests that arrive together after a drop share one planning instead of each planning a copy.
"""

import asyncio
import logging

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

TEXT = "MATCH (a:App {id: $app}) RETURN a.id AS id"


class Server:
    """Holds plans by statement text, as Neo4j does, and counts the statements that had to be planned."""

    def __init__(self) -> None:
        self.cached: set[str] = set()
        self.plannings = 0
        self.explains = 0
        self.fail_explain = False

    async def execute_query(self, query, parameters=None, txn_id=None, **kw) -> list[dict]:
        if query.startswith("CALL dbms.queryJmx"):
            return [{"started": 1000}]  # never restarted
        explain = "EXPLAIN " in query
        self.explains += explain
        if explain and self.fail_explain:
            raise RuntimeError("planner failed")
        text = query.replace("EXPLAIN ", "", 1)
        if text not in self.cached:
            self.plannings += 1
            await asyncio.sleep(0.01)  # whoever asks meanwhile plans a copy
            self.cached.add(text)
        return [] if explain else [{"id": (parameters or {}).get("app")}]

    def forget(self) -> None:
        self.cached.clear()
        self.plannings = self.explains = 0


def provider(server: Server, check_s: float = 30.0) -> Neo4jProvider:
    p = object.__new__(Neo4jProvider)
    p.logger = logging.getLogger("test_kh_dropped_plan")
    p.client = server
    p._KH_SERVER_CHECK_S = check_s  # off for unit tests elsewhere (tests/unit/conftest.py)
    return p


def unused_for(p: Neo4jProvider, seconds: float) -> None:
    confirmed = p._kh_confirmed()
    for plan_key in confirmed:
        confirmed[plan_key] -= seconds


async def _searches(p: Neo4jProvider, count: int = 12) -> None:
    rows = await asyncio.gather(*(p._kh_query(TEXT, {"app": f"app-{i:02}"}) for i in range(count)))
    assert rows == [[{"id": f"app-{i:02}"}] for i in range(count)]


@pytest.mark.asyncio
async def test_a_plan_dropped_without_a_restart_is_planned_once() -> None:
    server = Server()
    p = provider(server)
    await _searches(p)
    server.forget()
    unused_for(p, 31)
    await _searches(p)
    assert server.plannings == 1 and server.explains == 1


@pytest.mark.asyncio
async def test_a_plan_in_steady_use_is_not_asked_for_again() -> None:
    server = Server()
    p = provider(server)
    await _searches(p)
    for _ in range(3):
        unused_for(p, 20)  # each run confirms the plan, so the ages do not add up
        await _searches(p, 1)
    assert server.explains == 1


@pytest.mark.asyncio
async def test_a_plan_for_another_length_of_a_parameter_is_confirmed_on_its_own() -> None:
    server = Server()
    p = provider(server)
    await p._kh_query(TEXT, {"app": "short"})
    await asyncio.gather(*(p._kh_query(TEXT, {"app": "a" * 36}) for _ in range(3)))
    assert server.explains == 2  # the cache keeps a plan per size class of a string


@pytest.mark.asyncio
async def test_a_caller_with_its_own_limit_does_not_wait_for_the_confirmation() -> None:
    server = Server()
    p = provider(server)
    await p._kh_query(TEXT, {"app": "app-00"}, timeout=5.0)
    unused_for(p, 31)
    await p._kh_query(TEXT, {"app": "app-00"}, timeout=5.0)
    assert server.explains == 1  # the first planning only


@pytest.mark.asyncio
async def test_a_failed_confirmation_is_raised_and_asked_for_again() -> None:
    server = Server()
    p = provider(server)
    await _searches(p, 1)
    unused_for(p, 31)
    server.fail_explain = True
    with pytest.raises(RuntimeError, match="planner failed"):
        await _searches(p, 1)
    server.fail_explain = False
    await _searches(p, 1)
    assert server.explains == 3


@pytest.mark.asyncio
async def test_zero_turns_the_confirmation_off() -> None:
    server = Server()
    p = provider(server, check_s=0)
    await _searches(p)
    unused_for(p, 3600)
    await _searches(p)
    assert server.explains == 1
