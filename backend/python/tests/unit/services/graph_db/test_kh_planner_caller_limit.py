"""The access check keeps its own statement limit inside the Neo4j knowledge-hub planner.

Listing statements share one planner per statement text and may wait a minute for it. An access check passes its
own limit (2 s on a read): its wait for a plan, its own or another request's, and the read it runs stay within that
limit, so the check answers or fails closed in time. The planning itself keeps the planner's limit, so that a statement
slower to plan than one check may wait is planned for the next. A request without a limit keeps the planner's defaults.
"""

import asyncio
import logging
from types import SimpleNamespace

import pytest

from app.exceptions.graph_db_exceptions import KnowledgeHubListingBusy
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.support.settle import settle

STATEMENT = "MATCH (r:Record) RETURN r"


class HeldClient:
    """Holds every statement until ``release`` is set."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.calls: list[dict] = []
        self.cancelled = 0

    async def execute_query(self, query, parameters=None, txn_id=None, **kw) -> list[dict]:
        self.calls.append({"query": query, "txn_id": txn_id, **kw})
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return [{"n": len(self.calls)}]


def provider(client: HeldClient, wait_s: float = 5.0) -> Neo4jProvider:
    p = object.__new__(Neo4jProvider)
    p.logger = logging.getLogger("test_kh_planner_caller_limit")
    p.client = client
    p._KH_PLAN_WAIT_S = wait_s
    return p


@pytest.mark.asyncio
async def test_a_check_plans_a_cold_statement_under_the_planners_limit_and_reads_under_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [100.0]

    class Client(HeldClient):
        async def execute_query(self, query, parameters=None, txn_id=None, **kw) -> list[dict]:
            now[0] += 0.5
            return await super().execute_query(query, parameters, txn_id, **kw)

    client = Client()
    client.release.set()
    p = provider(client)
    monkeypatch.setattr("app.services.graph_db.neo4j.neo4j_provider.time", SimpleNamespace(monotonic=lambda: now[0]))

    await p._kh_query(STATEMENT, timeout=2.0)

    planning, read = [call.get("timeout") for call in client.calls]
    assert planning == Neo4jProvider._KH_QUERY_TIMEOUT_S
    assert read == 1.5  # what the wait for the planning left of the limit: the two together stay within it


@pytest.mark.asyncio
async def test_a_statement_slower_to_plan_than_a_checks_limit_is_planned_for_the_next_check() -> None:
    class Ended(Exception):
        code = "Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration"

    class SlowPlanner(HeldClient):
        """A server that needs 3 s to plan: it ends a planning sent with a shorter limit."""

        async def execute_query(self, query, parameters=None, txn_id=None, **kw) -> list[dict]:
            if "EXPLAIN" in query and kw["timeout"] < 3.0:
                self.calls.append({"query": query, "txn_id": txn_id, **kw})
                raise Ended
            return await super().execute_query(query, parameters, txn_id, **kw)

    client = SlowPlanner()
    p = provider(client)

    with pytest.raises(KnowledgeHubListingBusy) as busy:  # the first check fails closed at its own limit
        await settle(p._kh_query(STATEMENT, timeout=0.05))
    assert busy.value.timed_out

    client.release.set()  # the plan is made
    assert await settle(p._kh_query(STATEMENT, timeout=2.0))
    assert ["EXPLAIN" in call["query"] for call in client.calls] == [True, False]  # planned once, then read


@pytest.mark.asyncio
async def test_a_check_whose_limit_went_on_the_planning_sends_no_read(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]

    class Client(HeldClient):
        async def execute_query(self, query, parameters=None, txn_id=None, **kw) -> list[dict]:
            now[0] += 2.5  # the planning takes longer than the limit
            return await super().execute_query(query, parameters, txn_id, **kw)

    client = Client()
    client.release.set()
    p = provider(client)
    monkeypatch.setattr("app.services.graph_db.neo4j.neo4j_provider.time", SimpleNamespace(monotonic=lambda: now[0]))

    with pytest.raises(KnowledgeHubListingBusy) as busy:
        await p._kh_query(STATEMENT, timeout=2.0)
    assert busy.value.timed_out
    assert ["EXPLAIN" in call["query"] for call in client.calls] == [True]


@pytest.mark.asyncio
async def test_a_check_is_answered_at_its_limit_whatever_its_client_call_is_waiting_for() -> None:
    # The client gives its limit to the server only: a wait for a pooled connection or a retry can outlast it.
    client = HeldClient()
    p = provider(client)

    with pytest.raises(KnowledgeHubListingBusy) as busy:  # held while it plans
        await settle(p._kh_query(STATEMENT, timeout=0.05))
    assert busy.value.timed_out
    [planning] = p._kh_plans()[0].values()
    assert not planning.done()  # the planning goes on for the next check

    client.release.set()
    await settle(planning)
    client.release.clear()
    with pytest.raises(KnowledgeHubListingBusy) as busy:  # held while it reads
        await settle(p._kh_query(STATEMENT, timeout=0.05))
    assert busy.value.timed_out
    assert ["EXPLAIN" in call["query"] for call in client.calls] == [True, False]
    assert client.cancelled == 1  # the read nobody waits for any more


@pytest.mark.asyncio
async def test_a_check_waits_for_another_requests_plan_no_longer_than_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    client = HeldClient()
    # The planner's own wait outlasts the hang backstop: a check that waited for it would never settle.
    p = provider(client, wait_s=3600.0)
    listing = asyncio.create_task(p._kh_query(STATEMENT))
    await asyncio.sleep(0)

    with pytest.raises(KnowledgeHubListingBusy):
        await settle(p._kh_query(STATEMENT, timeout=0.05))
    # It gave up while the plan it waited for was still being made.
    assert not listing.done()

    # The listing's planner runs on under the planner's own limit, and its plan serves the next check.
    client.release.set()
    await listing
    assert client.calls[0]["timeout"] == Neo4jProvider._KH_QUERY_TIMEOUT_S
    # The look for a restarted server is taken off the limit: on a clock that stands still, nothing is.
    monkeypatch.setattr("app.services.graph_db.neo4j.neo4j_provider.time", SimpleNamespace(monotonic=lambda: 100.0))
    await p._kh_query(STATEMENT, timeout=2.0)
    assert 0 < client.calls[-1]["timeout"] <= 2.0  # what the read of the server's start time left of it
    assert len(client.calls) == 3  # one planning, two reads


@pytest.mark.asyncio
async def test_a_check_inside_a_transaction_keeps_its_limit() -> None:
    client = HeldClient()
    client.release.set()
    p = provider(client)

    await p._kh_query("RETURN 1", txn_id="txn-1", timeout=2.0)

    assert client.calls == [{"query": "RETURN 1", "txn_id": "txn-1", "plain": True, "timeout": 2.0}]


@pytest.mark.asyncio
async def test_a_listing_without_a_limit_keeps_the_planner_defaults() -> None:
    client = HeldClient()
    client.release.set()
    p = provider(client)

    await p._kh_query(STATEMENT)
    await p._kh_query(STATEMENT)

    assert [call["timeout"] for call in client.calls] == [Neo4jProvider._KH_QUERY_TIMEOUT_S] * 3
