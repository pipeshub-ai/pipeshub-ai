"""The grants reads of a flat Knowledge listing keep their plans, as the listing's other statements do: the one from an App,
and the one from a folder or record group below it.

A flat listing asks the first for several connectors at once. Sent straight to the client, every copy could wait on a plan of its
own; through ``_kh_query`` one request plans the text, the others wait for that plan, and the plan keeper keeps it young.
"""

import asyncio
import logging

import pytest

from app.core.org_context import for_org
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

ROW = {"granted": [["r1", "s1"], ["g1", None], ["r1", "s2"], [None, None]], "stampedAt": 5, "generation": 2, "fresh": True}


@pytest.fixture(autouse=True)
def _keeps_plans(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Neo4jProvider, "_KH_KEEP_PLANS", True)  # whatever NEO4J_KH_KEEP_PLANS was at import


class Client:
    """Holds every statement until ``release`` is set, and keeps what it was sent."""

    def __init__(self, row: dict) -> None:
        self.row = row
        self.calls: list[dict] = []
        self.sent = asyncio.Event()
        self.release = asyncio.Event()

    async def execute_query(self, query, parameters=None, txn_id=None, **kw) -> list[dict]:
        self.calls.append({"query": query, "parameters": parameters, "txn_id": txn_id, **kw})
        self.sent.set()
        await self.release.wait()
        return [self.row]


def provider(monkeypatch: pytest.MonkeyPatch, row: dict = ROW) -> tuple[Neo4jProvider, Client]:
    monkeypatch.setattr(Neo4jProvider, "_KH_SERVER_CHECK_S", 0)  # no read of the server's start time among the calls
    p = object.__new__(Neo4jProvider)
    p.logger = logging.getLogger("test_kh_grant_scopes_plan")
    p.client = Client(row)
    return p, p.client


@pytest.mark.asyncio
async def test_connectors_asked_at_once_wait_for_one_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    p, client = provider(monkeypatch)
    reads = [asyncio.create_task(p._kh_v3_connector_grant_scopes("u1", f"app-{i}", None)) for i in range(8)]
    await client.sent.wait()
    for _ in range(20):  # every other read gets its turn on the loop
        await asyncio.sleep(0)
    assert len(client.calls) == 1  # one copy plans; seven wait
    client.release.set()
    assert await asyncio.gather(*reads) == [({"r1": "s1", "g1": None}, (5, 2))] * 8
    assert {c["parameters"]["connector_id"] for c in client.calls} == {f"app-{i}" for i in range(8)}  # each reads its own
    planning, *own = [c["query"] for c in client.calls]
    assert len(own) == 8 and len(set(own)) == 1  # one text for every connector
    assert planning == own[0].replace("CYPHER replan=skip ", "CYPHER replan=skip EXPLAIN ", 1)


@pytest.mark.asyncio
async def test_the_warm_up_plans_the_text_a_listing_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    p, client = provider(monkeypatch, {**ROW, "granted": []})  # the two reads shape a grant differently
    client.release.set()
    with for_org("org-1", job="test"):
        await p.kh_warm_flat_reads("u1", "app-1")
        warmed = [c["query"] for c in client.calls]
        client.calls.clear()
        await p._kh_v3_connector_grant_scopes("u2", "app-2", None)  # a listing from the App
        await p.get_knowledge_hub_connector_grants("u2", "org-1", "app-2")  # one from a folder or record group
    app_listed, below_listed = [c["query"] for c in client.calls]  # another user's listing finds those plans
    app_plan, app_warmed, below_plan, below_warmed = warmed[:4]
    assert " EXPLAIN " in app_plan and app_warmed == app_listed
    assert " EXPLAIN " in below_plan and below_warmed == below_listed
    assert app_listed != below_listed


@pytest.mark.asyncio
@pytest.mark.parametrize("every_app", [False, True], ids=["one-page", "every-page"])
async def test_the_warm_up_plans_the_reads_of_the_other_connectors_for_a_user_of_one(
    monkeypatch: pytest.MonkeyPatch, every_app: bool,
) -> None:
    # The sample user may enter one connector only, whose browse never asks for the grants in others.
    p, client = provider(monkeypatch, {**ROW, "granted": [], "user": "u1", "app": "app-1", "ids": []})
    client.release.set()
    with for_org("org-1", job="test"):
        await p.kh_warm_flat_reads("u1", "app-1")
        assert len(p._kh_plans()[1]) == 5 and len(p._kh_statements()) == 5  # planned, and known to the plan refresh
        warmed = {c["query"] for c in client.calls}
        client.calls.clear()
        await p._kh_v3_cross("u2", "org-1", ["app-1", "app-2", "app-3"], "app-1", None, every_app=every_app)
    asked = [c["query"] for c in client.calls]
    assert len(asked) == 2 and not [q for q in asked if " EXPLAIN " in q]  # the holders and their grants: only the reads
    assert set(asked) <= warmed


@pytest.mark.asyncio
async def test_the_grants_below_an_app_wait_for_one_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    p, client = provider(monkeypatch, {"granted": ["r1", "g1", "r1", None]})
    with for_org("org-1", job="test"):
        reads = [asyncio.create_task(p.get_knowledge_hub_connector_grants("u1", "org-1", f"app-{i}")) for i in range(3)]
        await client.sent.wait()
        for _ in range(20):  # every other read gets its turn on the loop
            await asyncio.sleep(0)
        assert len(client.calls) == 1  # one copy plans; the others wait
        client.release.set()
        assert await asyncio.gather(*reads) == [["r1", "g1"]] * 3
    planning, *own = [c["query"] for c in client.calls]
    assert len(own) == 3 and len(set(own)) == 1 and own[0].startswith("CYPHER replan=skip ")
    assert planning == own[0].replace("CYPHER replan=skip ", "CYPHER replan=skip EXPLAIN ", 1)
    assert {c["parameters"]["connector_id"] for c in client.calls} == {"app-0", "app-1", "app-2"}  # each reads its own


@pytest.mark.asyncio
async def test_the_grants_below_an_app_run_in_the_callers_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    p, client = provider(monkeypatch, {"granted": ["r1"]})
    client.release.set()
    with for_org("org-1", job="test"):
        assert await p.get_knowledge_hub_connector_grants("u1", "org-1", "app-1", transaction="txn-1") == ["r1"]
    [call] = client.calls
    assert call["txn_id"] == "txn-1" and call["plain"] is True
    assert call["parameters"] == {"user_key": "u1", "connector_id": "app-1"}


@pytest.mark.asyncio
async def test_the_warm_up_gives_up_on_a_slow_plan_and_the_planning_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    p, client = provider(monkeypatch)
    monkeypatch.setattr(Neo4jProvider, "_KH_PLAN_WAIT_S", 0.01)
    warming = asyncio.create_task(p.kh_warm_flat_reads("u1", "app-1"))
    await asyncio.wait({warming}, timeout=2)
    assert warming.done(), "the warm-up waited for the planning"
    assert isinstance(warming.exception(), TimeoutError)
    planning, planned = p._kh_plans()
    [task] = planning.values()  # not cancelled with the wait
    client.release.set()
    await task
    await asyncio.sleep(0)
    assert len(planned) == 1 and len(client.calls) == 1


@pytest.mark.asyncio
async def test_inside_a_transaction_the_read_runs_in_it(monkeypatch: pytest.MonkeyPatch) -> None:
    p, client = provider(monkeypatch, {**ROW, "fresh": False})
    client.release.set()
    assert await p._kh_v3_connector_grant_scopes("u1", "app-1", "txn-1") == ({"r1": "s1", "g1": None}, None)
    [call] = client.calls
    assert call["txn_id"] == "txn-1" and call["plain"] is True
    assert call["parameters"] == {"user_key": "u1", "connector_id": "app-1"}
