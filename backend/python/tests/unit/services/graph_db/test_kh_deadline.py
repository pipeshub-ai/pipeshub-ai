"""A knowledge-hub listing on Neo4j answers by the web app's deadline, while a cold plan goes on being made.

The route sets a deadline inside the web app's own 90 s timeout. One request plans a cold statement and the others
with the same text wait for that plan (`test_kh_single_planner.py`). Every one of those waits, the planner's own
included, ends at the deadline with "took too long, try again": past it the browser has already shown a failure.
The planning itself is not cut short, so the plan is cached for the retry. A statement whose plan is cached carries
the time left as its server-side limit.
"""

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.localKB.api.knowledge_hub_router import _handle_get_nodes
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.exceptions.graph_db_exceptions import KnowledgeHubListingBusy
from app.services.graph_db.interface import graph_db_provider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.utils import request_deadline as request_deadline_module
from app.utils.request_deadline import deadline_after, seconds_left
from tests.support.settle import settle

TEXT = "MATCH (a:App) RETURN a"


class FakeClient:
    """Holds every statement until ``release`` is set; records what each was sent with."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.calls: list[dict[str, Any]] = []
        self.running = 0

    async def execute_query(self, query: str, parameters: dict | None = None, txn_id: str | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
        self.calls.append({"query": query, "txn_id": txn_id, **kw})
        self.running += 1
        try:
            await self.release.wait()
            return [{"n": len(self.calls)}]
        finally:
            self.running -= 1


def provider(client: Any, wait_s: float = 5.0) -> Neo4jProvider:  # noqa: ANN401
    p = object.__new__(Neo4jProvider)
    p.logger = logging.getLogger("test_kh_deadline")
    p.client = client
    p._KH_PLAN_WAIT_S = wait_s
    return p


async def _planned(p: Neo4jProvider, client: FakeClient) -> None:
    """Plan ``TEXT`` once, with no deadline."""
    client.release.set()
    await p._kh_query(TEXT)
    client.release.clear()


@pytest.mark.asyncio
async def test_a_waiter_is_answered_at_the_request_deadline_when_it_comes_before_the_plan_wait() -> None:
    client = FakeClient()
    p = provider(client, wait_s=30)
    planner = asyncio.create_task(p._kh_query(TEXT))
    await asyncio.sleep(0.01)
    started = asyncio.get_running_loop().time()
    with deadline_after(0.05), pytest.raises(KnowledgeHubListingBusy) as busy:
        await p._kh_query(TEXT)
    assert busy.value.timed_out and "took too long" in str(busy.value)
    # wall-clock-ok: the 0.05 s deadline against the 30 s plan wait it must not wait out
    assert asyncio.get_running_loop().time() - started < 5  # the deadline, not the 30 s plan wait
    assert len(client.calls) == 1 and client.running == 1  # the waiter planned nothing; the planning goes on
    client.release.set()
    assert await planner


@pytest.mark.asyncio
async def test_a_plan_wait_shorter_than_the_deadline_is_busy_not_timed_out() -> None:
    client = FakeClient()
    p = provider(client, wait_s=0.05)
    planner = asyncio.create_task(p._kh_query(TEXT))
    await asyncio.sleep(0.01)
    with deadline_after(30), pytest.raises(KnowledgeHubListingBusy) as busy:
        await p._kh_query(TEXT)
    assert not busy.value.timed_out
    client.release.set()
    await planner


@pytest.mark.asyncio
async def test_the_planners_own_request_is_answered_at_its_deadline_and_the_plan_is_still_made() -> None:
    client = FakeClient()
    p = provider(client)
    with deadline_after(0.05), pytest.raises(KnowledgeHubListingBusy) as busy:
        await p._kh_query(TEXT)
    assert busy.value.timed_out
    assert client.running == 1  # answering the request did not stop the planning
    assert client.calls[0]["timeout"] == Neo4jProvider._KH_QUERY_TIMEOUT_S  # the planner keeps its own limit
    client.release.set()
    await asyncio.sleep(0.01)
    planning, planned = p._kh_plans()
    assert not planning and len(planned) == 1
    assert await p._kh_query(TEXT)  # the retry finds the plan made and runs at once
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_the_planners_own_read_ends_at_what_the_planning_left_of_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(request_deadline_module, "time", SimpleNamespace(monotonic=lambda: now[0]))

    class Client(FakeClient):
        async def execute_query(self, query: str, *args: Any, **kw: Any) -> list[dict]:  # noqa: ANN401
            if "EXPLAIN " in query:
                self.calls.append({"query": query, **kw})
                now[0] += 9.95
                return []
            return await super().execute_query(query, *args, **kw)

    client = Client()
    with deadline_after(10.0), pytest.raises(KnowledgeHubListingBusy) as busy:
        await settle(provider(client)._kh_query(TEXT))
    assert busy.value.timed_out
    assert client.calls[1]["timeout"] == pytest.approx(0.05)  # the server ends the read by then too


@pytest.mark.asyncio
async def test_a_planned_statement_carries_the_time_left_as_its_limit() -> None:
    client = FakeClient()
    p = provider(client)
    await _planned(p, client)
    client.release.set()
    await p._kh_query(TEXT)
    assert client.calls[-1]["timeout"] == Neo4jProvider._KH_QUERY_TIMEOUT_S
    with deadline_after(30):
        await p._kh_query(TEXT)
    assert 29 < client.calls[-1]["timeout"] <= 30


@pytest.mark.asyncio
async def test_a_planned_statement_held_up_by_the_client_is_answered_at_the_deadline() -> None:
    # A pooled connection the client waits for, or a lost one it retries: the request still answers by its deadline.
    client = FakeClient()
    p = provider(client)
    await _planned(p, client)
    with deadline_after(0.05), pytest.raises(KnowledgeHubListingBusy) as busy:
        await p._kh_query(TEXT)
    assert busy.value.timed_out
    await asyncio.sleep(0.01)
    assert client.running == 0  # the held statement was given up, not left running in this process


@pytest.mark.asyncio
async def test_nothing_is_sent_after_the_deadline() -> None:
    client = FakeClient()
    p = provider(client)
    with deadline_after(0.001):
        await asyncio.sleep(0.01)
        with pytest.raises(KnowledgeHubListingBusy) as busy:
            await p._kh_query(TEXT)
    assert busy.value.timed_out and client.calls == []


@pytest.mark.asyncio
async def test_a_statement_the_database_ends_at_its_limit_says_it_took_too_long() -> None:
    class Ended(Exception):
        code = "Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration"

    async def ended(*_a: object, **_k: object) -> None:
        raise Ended

    with pytest.raises(KnowledgeHubListingBusy) as busy:
        await provider(SimpleNamespace(execute_query=ended))._kh_query("RETURN 1")
    assert busy.value.timed_out and not busy.value.out_of_memory


@pytest.mark.asyncio
@pytest.mark.parametrize("second_deadline", [30, None], ids=["later-deadline", "no-deadline"])
async def test_a_shared_lookup_ended_by_the_first_requests_deadline_still_answers_the_second(second_deadline: float | None) -> None:
    client = FakeClient()
    p = provider(client)

    async def browse(seconds: float | None) -> list[str]:
        with deadline_after(seconds):
            return await p._kh_v3_shared(("grantees", "u1", "o1", "c1"), lambda: p._kh_v3_connector_grantees("u1", "c1", None))

    first = asyncio.create_task(browse(0.05))
    second = asyncio.create_task(browse(second_deadline))
    with pytest.raises(KnowledgeHubListingBusy) as busy:
        await first
    assert busy.value.timed_out
    assert len(client.calls) == 1  # one lookup for both, and its planning goes on
    client.release.set()
    assert await second == []


@pytest.mark.asyncio
async def test_a_request_that_joined_a_shared_lookup_is_answered_at_its_own_earlier_deadline() -> None:
    p = provider(FakeClient())
    release = asyncio.Event()
    calls = 0

    async def compute() -> list[str]:
        nonlocal calls
        calls += 1
        await release.wait()
        return ["g1"]

    async def browse(seconds: float | None) -> list[str]:
        with deadline_after(seconds):
            return await p._kh_v3_shared(("grantees", "u1"), compute)

    first = asyncio.create_task(browse(30))
    await asyncio.sleep(0)
    with pytest.raises(KnowledgeHubListingBusy) as busy:
        await asyncio.wait_for(browse(0.05), 5)  # the bound only stops a broken build from hanging
    assert busy.value.timed_out
    third = asyncio.create_task(browse(None))
    await asyncio.sleep(0)
    release.set()
    assert await first == await third == ["g1"]  # the lookup went on for the others
    assert calls == 1


@pytest.mark.asyncio
async def test_a_joiner_under_the_same_deadline_does_not_ask_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """One request's parallel reads share its deadline: the lookup that deadline ended is over for all of them, however
    far the clock moved between two reads of it."""
    p = provider(FakeClient())
    calls = 0

    async def compute() -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        over.append(request_deadline_module.request_deadline() + 1e-9)
        raise KnowledgeHubListingBusy(timed_out=True)

    ticks, over = iter(range(10_000)), []
    # Each read comes later after the one before it than the last did, until the deadline has just passed.
    clock = SimpleNamespace(monotonic=lambda: over[0] if over else next(ticks) ** 2 * 1e-6)
    monkeypatch.setattr(request_deadline_module, "time", clock)
    monkeypatch.setattr(graph_db_provider, "time", clock)
    with deadline_after(30):
        results = await asyncio.gather(*(p._kh_v3_shared(("grantees", "u1"), compute) for _ in range(2)), return_exceptions=True)
    assert all(isinstance(r, KnowledgeHubListingBusy) for r in results)
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("second_deadline", [60, None], ids=["later-deadline", "no-deadline"])
async def test_a_shared_lookup_the_database_ended_before_the_first_deadline_is_not_asked_again(second_deadline: float | None) -> None:
    p = provider(FakeClient())
    calls = 0

    async def compute() -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        raise KnowledgeHubListingBusy(timed_out=True)  # the statement's own limit on the server, long before 30 s

    async def browse(seconds: float | None) -> None:
        with deadline_after(seconds):
            await p._kh_v3_shared(("grantees", "u1"), compute)

    results = await asyncio.gather(browse(30), browse(second_deadline), return_exceptions=True)
    assert all(isinstance(r, KnowledgeHubListingBusy) for r in results)
    assert calls == 1


@pytest.mark.asyncio
async def test_a_shared_lookup_that_timed_out_without_a_deadline_is_not_asked_again() -> None:
    p = provider(FakeClient())
    calls = 0

    async def compute() -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        raise KnowledgeHubListingBusy(timed_out=True)  # the statement's own limit on the server

    results = await asyncio.gather(*(p._kh_v3_shared(("grantees", "u1"), compute) for _ in range(2)), return_exceptions=True)
    assert all(isinstance(r, KnowledgeHubListingBusy) for r in results)
    assert calls == 1


@pytest.mark.asyncio
async def test_the_route_lists_under_the_knowledge_hub_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KNOWLEDGE_HUB_DEADLINE_SECONDS", "40")
    seen: list[float | None] = []

    async def get_nodes(**_kwargs: object) -> SimpleNamespace:
        seen.append(seconds_left())
        return SimpleNamespace(success=False, error="The listing took too long. Please try again in a moment.", errorCode=503)

    request = MagicMock()
    request.state.user = {"userId": "user-1", "orgId": "org-1", "role": "member"}
    service = SimpleNamespace(get_nodes=get_nodes)
    kwargs: dict[str, Any] = {
        "parent_id": None, "parent_type": None, "only_containers": False, "page": 1, "limit": 50,
        "sort_by": "name", "sort_order": "asc", "q": None, "node_types": None, "record_types": None,
        "origins": None, "connector_ids": None, "indexing_status": None, "created_at": None,
        "updated_at": None, "size": None, "flattened": None, "include": None, "cursor": None,
    }
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as refused:
        await _handle_get_nodes(request=request, knowledge_hub_service=service, **kwargs)  # type: ignore[arg-type]
    assert seen and seen[0] is not None and 39 < seen[0] <= 40
    assert seconds_left() is None
    # Busy, not broken: the web app is told to come back, with the reason.
    assert refused.value.status_code == 503 and refused.value.headers == {"Retry-After": "5"}
    assert "took too long" in refused.value.detail


class PooledDriver:
    """A driver whose sessions wait ``acquire`` seconds for a pooled connection before sending RUN, then end as scripted.

    ``sent`` records the server-side limit of each RUN that reached the server: what a real pool wait or a retry after a lost
    connection would send through ``Neo4jClient.execute_query``. ``cancelled`` is set when a wait for a connection is cancelled,
    the proof that no RUN can follow it."""

    def __init__(self, steps: list[tuple[float, Exception | None]]) -> None:
        self.steps = steps
        self.sent: list[float | None] = []
        self.cancelled = asyncio.Event()

    def session(self, **_kw: Any) -> "PooledDriver._Session":  # noqa: ANN401
        return PooledDriver._Session(self)

    async def verify_connectivity(self) -> None:
        return None

    class _Session:
        def __init__(self, driver: "PooledDriver") -> None:
            self.driver = driver

        async def __aenter__(self) -> "PooledDriver._Session":
            return self

        async def __aexit__(self, *_exc: object) -> bool:
            return False

        async def run(self, statement: Any, parameters: dict | None = None) -> Any:  # noqa: ANN401
            acquire, outcome = self.driver.steps.pop(0)
            try:
                await asyncio.sleep(acquire)
            except asyncio.CancelledError:
                self.driver.cancelled.set()
                raise
            self.driver.sent.append(getattr(statement, "timeout", None))
            if outcome is not None:
                raise outcome
            result = MagicMock()
            result.keys = MagicMock(return_value=["n"])
            result.values = AsyncMock(return_value=[[1]])
            result.data = AsyncMock(return_value=[{"n": 1}])
            return result


def _pooled_client(driver: PooledDriver) -> Any:  # noqa: ANN401
    from app.services.graph_db.neo4j.neo4j_client import Neo4jClient

    client = Neo4jClient(uri="bolt://localhost:7687", username="neo4j", password="pw", database="neo4j", logger=MagicMock())
    client.driver = driver  # type: ignore[assignment]
    return client


@pytest.mark.asyncio
async def test_a_statement_waiting_for_a_pooled_connection_at_the_deadline_is_never_sent() -> None:
    driver = PooledDriver([(0, None), (0, None), (30, None)])
    p = provider(_pooled_client(driver))
    await p._kh_query(TEXT)      # planned and run, with no deadline
    with deadline_after(0.05), pytest.raises(KnowledgeHubListingBusy) as busy:
        await p._kh_query(TEXT)
    assert busy.value.timed_out
    await asyncio.wait_for(driver.cancelled.wait(), 5)      # the wait for a connection was given up, not left to send later
    assert len(driver.sent) == 2, "a RUN was sent after the request was answered"


@pytest.mark.asyncio
async def test_a_retry_after_a_lost_connection_is_not_sent_past_the_deadline() -> None:
    from neo4j.exceptions import ServiceUnavailable

    # The first attempt reaches the server and loses its connection; the client's retry waits for another one past the deadline.
    driver = PooledDriver([(0, None), (0, None), (0.05, ServiceUnavailable("connection reset")), (30, None), (30, None)])
    p = provider(_pooled_client(driver))
    await p._kh_query(TEXT)
    with deadline_after(0.2), pytest.raises(KnowledgeHubListingBusy) as busy:
        await p._kh_query(TEXT)
    assert busy.value.timed_out
    await asyncio.wait_for(driver.cancelled.wait(), 5)
    assert len(driver.sent) == 3, "the retry was sent after the request was answered"
    assert 0 < driver.sent[2] <= 0.2      # the attempt that was sent carried no more than the time left


@pytest.mark.asyncio
@pytest.mark.parametrize("hangs", ["user", "demo"])
async def test_a_read_before_the_listing_that_hangs_is_answered_at_the_deadline(hangs: str) -> None:
    """The store stops answering before the listing's first statement: who asks, or which demo data they hide."""
    client = FakeClient()
    service = KnowledgeHubService(logging.getLogger("test_kh_deadline"), provider(client))
    if hangs == "demo":
        service._resolve_user = AsyncMock(return_value={"_key": "u-key"})
        service._excluded_apps = lambda *_: client.execute_query("demo")

    with deadline_after(0.05):
        answer = await asyncio.wait_for(service.get_nodes(user_id="u1", org_id="org-1"), 5)

    assert answer.errorCode == 503 and "took too long" in answer.error
    await asyncio.sleep(0)
    assert client.running == 0  # ended, not left to hold its connection
