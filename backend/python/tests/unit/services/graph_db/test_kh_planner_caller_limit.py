"""The access check keeps its own statement limit inside the Neo4j knowledge-hub planner.

Listing statements share one planner per statement text and may wait a minute for it. An access check passes its
own limit (2 s on a read): its wait for another request's plan, and every statement it runs, stay within that limit,
so the check answers or fails closed in time. A request without a limit keeps the planner's defaults.
"""

import asyncio
import logging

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

    async def execute_query(self, query, parameters=None, txn_id=None, **kw) -> list[dict]:
        self.calls.append({"query": query, "txn_id": txn_id, **kw})
        await self.release.wait()
        return [{"n": len(self.calls)}]


def provider(client: HeldClient, wait_s: float = 5.0) -> Neo4jProvider:
    p = object.__new__(Neo4jProvider)
    p.logger = logging.getLogger("test_kh_planner_caller_limit")
    p.client = client
    p._KH_PLAN_WAIT_S = wait_s
    return p


@pytest.mark.asyncio
async def test_a_check_plans_a_cold_statement_under_its_own_limit() -> None:
    client = HeldClient()
    client.release.set()
    p = provider(client)

    await p._kh_query(STATEMENT, timeout=2.0)

    assert len(client.calls) == 1
    assert 0 < client.calls[0]["timeout"] <= 2.0


@pytest.mark.asyncio
async def test_a_check_waits_for_another_requests_plan_no_longer_than_its_limit() -> None:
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
    await p._kh_query(STATEMENT, timeout=2.0)
    assert 0 < client.calls[-1]["timeout"] <= 2.0
    assert len(client.calls) == 2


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

    assert [call["timeout"] for call in client.calls] == [Neo4jProvider._KH_QUERY_TIMEOUT_S] * 2


@pytest.mark.asyncio
async def test_timed_planner_expires_at_client_deadline_and_longer_waiter_retries() -> None:
    from unittest.mock import patch

    from app.services.graph_db.common import transaction_timeout as tt_mod
    from app.services.graph_db.neo4j import neo4j_provider as neo4j_mod
    from app.utils import request_deadline as deadline_mod

    first_started = asyncio.Event()
    waiter_joined = asyncio.Event()
    expire_planner = asyncio.Event()
    release_first = asyncio.Event()
    calls = 0

    class TwoCallClient:
        async def execute_query(self, query, parameters=None, txn_id=None, **kw) -> list[dict]:
            nonlocal calls
            calls += 1
            if calls == 1:
                first_started.set()
                await release_first.wait()
                return [{"n": 1}]
            return [{"n": 2}]

    p = object.__new__(Neo4jProvider)
    p.logger = logging.getLogger("test_kh_planner_caller_limit")
    p.client = TwoCallClient()
    p._KH_PLAN_WAIT_S = 5.0
    p._KH_SERVER_CHECK_S = 0.0

    real_wait = asyncio.wait
    real_wait_for = neo4j_mod.asyncio.wait_for
    longer_waiter: asyncio.Task[list[dict]] | None = None

    async def _spy_wait_for(fut, timeout=None):  # noqa: ANN202
        if longer_waiter is not None and asyncio.current_task() is longer_waiter:
            waiter_joined.set()
        return await real_wait_for(fut, timeout=timeout)

    async def _gate_planner_wait(
        fs: set[asyncio.Task[object]],
        *,
        timeout: float | None = None,
        return_when: str = asyncio.FIRST_COMPLETED,
    ) -> tuple[set[asyncio.Task[object]], set[asyncio.Task[object]]]:
        if timeout is None or expire_planner.is_set():
            return await real_wait(fs, timeout=timeout, return_when=return_when)
        gate = asyncio.create_task(expire_planner.wait())
        try:
            done, _ = await real_wait({*fs, gate}, return_when=asyncio.FIRST_COMPLETED)
            if gate in done and not any(t in done for t in fs):
                return set(), set(fs)
            return {t for t in fs if t in done}, {t for t in fs if t not in done}
        finally:
            if not gate.done():
                gate.cancel()

    try:
        with (
            patch.object(tt_mod, "READ_CLIENT_GRACE_SECONDS", 5.0),
            patch.object(neo4j_mod.asyncio, "wait_for", side_effect=_spy_wait_for),
            patch.object(asyncio, "wait", side_effect=_gate_planner_wait),
        ):
            short_planner = asyncio.create_task(p._kh_query(STATEMENT, timeout=0.05))
            await settle(first_started.wait())
            longer_waiter = asyncio.create_task(p._kh_query(STATEMENT, timeout=5.0))
            await settle(waiter_joined.wait())

            # Short caller's 50 ms wait expires while the shared planner task is still pending.
            with pytest.raises(TimeoutError):
                await settle(short_planner)
            planning, planned = p._kh_plans()
            assert len(planning) == 1
            assert not next(iter(planning.values())).done()
            assert not longer_waiter.done()

            # Now allow the shared planner's own client deadline to expire; the longer waiter retries.
            expire_planner.set()
            assert await settle(longer_waiter) == [{"n": 2}]
            assert calls == 2
            planning, planned = p._kh_plans()
            assert not planning and len(planned) == 1
    finally:
        expire_planner.set()
        release_first.set()
        if deadline_mod._DETACHED_TIMED_OUT_TASKS:
            await settle(asyncio.gather(*list(deadline_mod._DETACHED_TIMED_OUT_TASKS), return_exceptions=True))
