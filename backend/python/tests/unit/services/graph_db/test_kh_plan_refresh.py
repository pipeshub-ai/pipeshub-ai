"""The plan keeper plans the listing statements in use again before their cached plans age into Neo4j's stale range.

A statement's plan is made again (``EXPLAIN``, ``replan=force``) only once it is older than the refresh age and a request
has run the statement since; a statement idle for a day is forgotten. Lists are not kept, only their type.
"""

import asyncio
import logging

import pytest

from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


class Client:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def execute_query(self, query, parameters=None, txn_id=None, **kw) -> list[dict]:
        self.calls.append({"query": query, "parameters": parameters, "txn_id": txn_id, **kw})
        return [{"ok": True}]


def provider() -> tuple[Neo4jProvider, Client]:
    p = object.__new__(Neo4jProvider)
    p.logger = logging.getLogger("test_kh_plan_refresh")
    p.client = Client()
    return p, p.client


def age(p: Neo4jProvider, seconds: float) -> None:
    """Every statement planned and last run ``seconds`` earlier than recorded."""
    for entry in p._kh_statements().values():
        entry[2] -= seconds
        entry[3] -= seconds


QUERY = "MATCH (a:App {id: $app_id}) WHERE a.id IN $gated RETURN a"


@pytest.mark.asyncio
async def test_a_statement_in_use_is_planned_again_once_its_plan_is_old() -> None:
    p, client = provider()
    await p._kh_query(QUERY, {"app_id": "a1", "gated": ["a1", "a2"]})
    assert await p.kh_refresh_plans(max_age=3600) == 0  # young
    age(p, 7200)
    assert await p.kh_refresh_plans(max_age=3600) == 0  # old, but no request has run it since it was planned
    await p._kh_query(QUERY, {"app_id": "a2", "gated": ["a2"]})
    client.calls.clear()
    assert await p.kh_refresh_plans(max_age=3600) == 1
    [call] = client.calls
    assert call["query"].startswith("CYPHER replan=force EXPLAIN MATCH (a:App")
    # The lists travel in one map (`_kh_query`), kept empty: the plan cache keys them by type only.
    assert call["parameters"] == {"app_id": "a1", p._KH_LISTS: {"gated": []}}
    assert await p.kh_refresh_plans(max_age=3600) == 0  # just planned


@pytest.mark.asyncio
async def test_the_grantee_lookup_keeps_its_plan_and_is_planned_again_off_the_request_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Neo4jProvider, "_KH_KEEP_PLANS", True)  # whatever NEO4J_KH_KEEP_PLANS was at import
    p, client = provider()
    await p._kh_v3_connector_grantees("u1", "c1", None)
    planning, first = client.calls  # a cold statement is planned, then read
    assert planning["query"].startswith("CYPHER replan=skip EXPLAIN MATCH (u:User {id: $user_key})")
    assert first["query"] == planning["query"].replace("EXPLAIN ", "", 1)
    assert first["parameters"] == planning["parameters"] == {"user_key": "u1", "connector_id": "c1"}
    age(p, 7200)
    client.calls.clear()
    await p._kh_v3_connector_grantees("u2", "c2", None)
    assert [c["query"] for c in client.calls] == [first["query"]]  # the plan is kept: only the read
    client.calls.clear()
    assert await p.kh_refresh_plans(max_age=3600) == 1
    [call] = client.calls
    assert call["query"].startswith("CYPHER replan=force EXPLAIN MATCH (u:User {id: $user_key})")


@pytest.mark.asyncio
async def test_the_grantee_lookup_inside_a_transaction_runs_in_it_as_written() -> None:
    p, client = provider()
    await p._kh_v3_connector_grantees("u1", "c1", "txn-1")
    [call] = client.calls
    assert call["txn_id"] == "txn-1" and call["plain"] is True
    assert "CYPHER" not in call["query"]
    assert p._kh_statements() == {}


@pytest.mark.asyncio
async def test_the_holders_lookup_across_connectors_keeps_its_plan_and_is_planned_again_by_the_keeper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Neo4jProvider, "_KH_KEEP_PLANS", True)  # whatever NEO4J_KH_KEEP_PLANS was at import
    p, client = provider()

    async def answer(query, parameters=None, txn_id=None, **kw) -> list[dict]:
        client.calls.append({"query": query, "parameters": parameters, "txn_id": txn_id, **kw})
        return [{"user": "u1", "orgs": ["o1"], "badges": ["g1"], "linked": [["c2", "s1"]]}]

    client.execute_query = answer
    holders = ([["u1", None], ["o1", None], ["g1", None], ["s1", "c2"]], [])
    assert await p._kh_v3_cross_read("u1", ["c2"], None, with_ids=False) == holders
    planning, sent = client.calls  # a cold statement is planned, then read
    assert planning["query"].startswith("CYPHER replan=skip EXPLAIN MATCH (u:User {id: $user_key})")
    assert sent["query"] == planning["query"].replace("EXPLAIN ", "", 1) and sent["plain"] is True
    assert sent["parameters"] == planning["parameters"] == {"user_key": "u1"}

    age(p, 7200)
    client.calls.clear()
    await p._kh_v3_cross_read("u2", ["c3"], None, with_ids=False)
    assert [c["query"] for c in client.calls] == [sent["query"]]  # the plan is kept: only the read
    client.calls.clear()
    assert await p.kh_refresh_plans(max_age=3600) == 1
    [call] = client.calls
    assert call["query"].startswith("CYPHER replan=force EXPLAIN MATCH (u:User {id: $user_key})") and "AS linked" in call["query"]

    # Inside a transaction the statement runs on that transaction, as it is.
    client.calls.clear()
    assert await p._kh_v3_cross_read("u1", ["c2"], "txn-1", with_ids=False) == holders
    [call] = client.calls
    assert call["txn_id"] == "txn-1" and call["plain"] is True and "CYPHER" not in call["query"]


@pytest.mark.asyncio
async def test_the_grants_read_of_an_opened_connector_keeps_its_plan_and_is_planned_again_by_the_keeper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Neo4jProvider, "_KH_KEEP_PLANS", True)  # whatever NEO4J_KH_KEEP_PLANS was at import
    p, client = provider()

    async def open_connector(user_key: str, transaction: str | None = None) -> tuple:
        return await p._kh_v3_grants_and_chain_top_groups(
            user_key, "org1", "app1", None, transaction, with_ids=False, app_children_only=True)

    async def answer(query, parameters=None, txn_id=None, **kw) -> list[dict]:
        client.calls.append({"query": query, "parameters": parameters, "txn_id": txn_id, **kw})
        return [{"granted": ["r1", "r1", "r2"], "byGroups": [{"ownGroups": ["g1"], "ids": ["r1"]}]}]

    client.execute_query = answer
    assert await open_connector("u1") == (["r1", "r2"], [{"ownGroups": ["g1"], "ids": ["r1"]}])
    planning, sent = [c for c in client.calls if "byGroups" in c["query"]]  # a cold statement is planned, then read
    assert planning["query"].startswith("CYPHER replan=skip EXPLAIN MATCH (u:User")
    assert sent["query"] == planning["query"].replace("EXPLAIN ", "", 1) and sent["plain"] is True
    assert sent["parameters"] == planning["parameters"] == {"user_key": "u1", "connector_id": "app1", "org_id": "org1", "only_group": None}

    age(p, 7200)
    client.calls.clear()
    assert await open_connector("u2") == (["r1", "r2"], [{"ownGroups": ["g1"], "ids": ["r1"]}])
    [again] = [c for c in client.calls if "byGroups" in c["query"]]  # the plan is kept: only the read
    assert again["query"] == sent["query"]
    assert again["parameters"] == {**sent["parameters"], "user_key": "u2"}
    client.calls.clear()
    assert await p.kh_refresh_plans(max_age=3600) == 1
    [call] = client.calls
    assert call["query"].startswith("CYPHER replan=force EXPLAIN MATCH (u:User") and "byGroups" in call["query"]
    assert call["parameters"] == sent["parameters"]  # a stand-in for the plan: it returns no rows to anyone

    # Inside a transaction the statement runs on that transaction, as it is.
    client.calls.clear()
    await open_connector("u1", "txn-1")
    [call] = client.calls
    assert call["txn_id"] == "txn-1" and "replan" not in call["query"]
    assert call["parameters"] == sent["parameters"]


@pytest.mark.asyncio
async def test_the_access_gate_keeps_its_plan_and_is_planned_again_by_the_keeper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Neo4jProvider, "_KH_KEEP_PLANS", True)  # whatever NEO4J_KH_KEEP_PLANS was at import
    p, client = provider()

    async def answer(query, parameters=None, txn_id=None, **kw) -> list[dict]:
        client.calls.append({"query": query, "parameters": parameters, "txn_id": txn_id, **kw})
        return [{"grantees": ["u1", "g1", "u1"], "gatedApps": ["a1", "a1"]}]

    client.execute_query = answer
    assert await p.get_knowledge_hub_access_context_v2("u1", "org1") == {"grantee_ids": ["u1", "g1"], "gated_app_ids": ["a1"]}
    planning, sent = client.calls  # a cold statement is planned, then read
    assert planning["query"].startswith("CYPHER replan=skip EXPLAIN MATCH (u:User {id: $user_key})")
    assert sent["query"] == planning["query"].replace("EXPLAIN ", "", 1) and sent["plain"] is True
    assert sent["parameters"] == planning["parameters"] == {"user_key": "u1", "org_id": "org1"}

    age(p, 7200)
    client.calls.clear()
    await p.get_knowledge_hub_access_context_v2("u2", "org1")
    assert [c["query"] for c in client.calls] == [sent["query"]]  # the plan is kept: only the read
    client.calls.clear()
    assert await p.kh_refresh_plans(max_age=3600) == 1
    [call] = client.calls
    assert call["query"].startswith("CYPHER replan=force EXPLAIN MATCH (u:User {id: $user_key})") and "gatedApps" in call["query"]

    # Inside a transaction the statement runs on that transaction, as it is.
    client.calls.clear()
    await p.get_knowledge_hub_access_context_v2("u1", "org1", transaction="txn-1")
    [call] = client.calls
    assert call["txn_id"] == "txn-1" and call["plain"] is True and "replan" not in call["query"]


@pytest.mark.asyncio
async def test_the_read_of_every_grant_keeps_its_plan_and_is_planned_again_by_the_keeper(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Neo4jProvider, "_KH_KEEP_PLANS", True)  # whatever NEO4J_KH_KEEP_PLANS was at import
    p, client = provider()

    async def answer(query, parameters=None, txn_id=None, **kw) -> list[dict]:
        client.calls.append({"query": query, "parameters": parameters, "txn_id": txn_id, **kw})
        return [{"grantees": ["u1", "g1"], "gatedApps": ["a1", "a2"],
                 "grantSets": [{"connectorId": "a1", "ids": ["r1", "r1"]}, {"connectorId": "not-gated", "ids": ["r2"]}]}]

    client.execute_query = answer
    assert await p.get_knowledge_hub_access_v3("u1", "org1") == {
        "grantee_ids": ["u1", "g1"], "gated_app_ids": ["a1", "a2"], "by_connector": {"a1": ["r1"], "a2": []}}
    planning, sent = client.calls  # a cold statement is planned, then read
    assert planning["query"].startswith("CYPHER replan=skip EXPLAIN MATCH (u:User {id: $user_key})")
    assert sent["query"] == planning["query"].replace("EXPLAIN ", "", 1) and sent["plain"] is True
    assert sent["parameters"] == planning["parameters"] == {"user_key": "u1", "org_id": "org1"}

    age(p, 7200)
    client.calls.clear()
    await p.get_knowledge_hub_access_v3("u2", "org1", timeout=2.0)
    [again] = client.calls  # the plan is kept: only the read, under its caller's limit
    assert again["query"] == sent["query"] and 0 < again["timeout"] <= 2.0
    client.calls.clear()
    assert await p.kh_refresh_plans(max_age=3600) == 1
    [call] = client.calls
    assert call["query"].startswith("CYPHER replan=force EXPLAIN MATCH (u:User {id: $user_key})") and "grantSets" in call["query"]

    # Inside a transaction the statement runs on that transaction, as it is.
    client.calls.clear()
    await p.get_knowledge_hub_access_v3("u1", "org1", transaction="txn-1", timeout=2.0)
    [call] = client.calls
    assert call["txn_id"] == "txn-1" and call["plain"] is True and call["timeout"] == 2.0 and "replan" not in call["query"]


@pytest.mark.asyncio
async def test_an_idle_statement_is_forgotten_and_zero_turns_it_off() -> None:
    p, client = provider()
    await p._kh_query(QUERY, {"app_id": "a1", "gated": []})
    assert await p.kh_refresh_plans(max_age=0) == 0
    age(p, p._KH_PLAN_IDLE_S + 1)
    assert await p.kh_refresh_plans(max_age=3600) == 0
    assert p._kh_statements() == {}


@pytest.mark.asyncio
async def test_a_failed_refresh_leaves_the_statement_for_the_next_run() -> None:
    p, client = provider()
    await p._kh_query(QUERY, {"app_id": "a1", "gated": []})
    age(p, 7200)
    await p._kh_query(QUERY, {"app_id": "a1", "gated": []})

    async def down(*_a: object, **_k: object) -> None:
        raise RuntimeError("unavailable")

    p.client = type("Down", (), {"execute_query": staticmethod(down)})()
    assert await p.kh_refresh_plans(max_age=3600) == 0
    p.client = client
    assert await p.kh_refresh_plans(max_age=3600) == 1


@pytest.mark.asyncio
async def test_a_string_of_another_size_class_is_kept_and_planned_again_on_its_own() -> None:
    # The plan cache keys a top-level string by its size class: "ab" and a 40-character search are two plans.
    p, client = provider()
    long_q = "x" * 40
    for q in ("ab", long_q):
        await p._kh_query(QUERY, {"app_id": "a1", "q": q, "gated": []})
    assert len(p._kh_statements()) == 2
    age(p, 7200)
    for q in ("cd", "y" * 40):
        await p._kh_query(QUERY, {"app_id": "a1", "q": q, "gated": []})
    client.calls.clear()
    assert await p.kh_refresh_plans(max_age=3600) == 2
    assert sorted(len(c["parameters"]["q"]) for c in client.calls) == [2, 40]


async def _settled() -> None:
    """The background planning a read started has run."""
    for task in [t for t in asyncio.all_tasks() if t.get_name() == "kh-plan-renew"]:
        await task


@pytest.mark.asyncio
async def test_without_a_keeper_the_next_use_renews_an_old_plan_once_and_does_not_wait_for_it() -> None:
    p, client = provider()
    p._KH_PLAN_REFRESH_S = 3600.0
    await p._kh_query(QUERY, {"app_id": "a1", "gated": ["a1"]})
    age(p, 2 * 3600)
    client.calls.clear()
    await p._kh_query(QUERY, {"app_id": "a1", "gated": ["a1"]})
    await _settled()
    assert not [c for c in client.calls if "replan=force" in c["query"]]  # a keeper may still be on its way

    age(p, 2 * 3600)
    release = asyncio.Event()
    send = client.execute_query

    async def held(query, parameters=None, txn_id=None, **kw) -> list[dict]:
        rows = await send(query, parameters, txn_id, **kw)
        if "replan=force" in query:
            await release.wait()
        return rows

    client.execute_query = held
    client.calls.clear()
    for _ in range(3):  # answered while the planning is held
        assert await p._kh_query(QUERY, {"app_id": "a2", "gated": ["a1", "a2"]}) == [{"ok": True}]
    release.set()
    await _settled()
    [renewed] = [c for c in client.calls if "replan=force" in c["query"]]
    assert renewed["query"].startswith("CYPHER replan=force EXPLAIN MATCH (a:App")
    assert renewed["parameters"] == {"app_id": "a1", p._KH_LISTS: {"gated": []}}  # no request's lists are kept


@pytest.mark.asyncio
async def test_a_renewal_that_fails_fails_no_request_and_zero_turns_it_off() -> None:
    p, client = provider()
    p._KH_PLAN_REFRESH_S = 3600.0
    await p._kh_query(QUERY, {"app_id": "a1", "gated": []})
    age(p, 4 * 3600)
    send = client.execute_query

    async def failing(query, parameters=None, txn_id=None, **kw) -> list[dict]:
        rows = await send(query, parameters, txn_id, **kw)
        if "replan=force" in query:
            raise RuntimeError("planner failed")
        return rows

    client.execute_query = failing
    assert await p._kh_query(QUERY, {"app_id": "a1", "gated": []}) == [{"ok": True}]
    await _settled()
    assert len([c for c in client.calls if "replan=force" in c["query"]]) == 1

    await p._kh_query(QUERY, {"app_id": "a1", "gated": []})
    await _settled()
    assert len([c for c in client.calls if "replan=force" in c["query"]]) == 1  # not at once
    age(p, 3601)
    await p._kh_query(QUERY, {"app_id": "a1", "gated": []})
    await _settled()
    assert len([c for c in client.calls if "replan=force" in c["query"]]) == 2  # one refresh age later, not three

    p._KH_PLAN_REFRESH_S = 0
    age(p, 9 * 3600)
    client.calls.clear()
    await p._kh_query(QUERY, {"app_id": "a1", "gated": []})
    await _settled()
    assert not [c for c in client.calls if "replan=force" in c["query"]]
