"""The reads that decide what a person may search keep their query plans.

Each takes Neo4j seconds to plan and milliseconds to run, so a question asked after the cached plan went stale waited for the
planning, and requests that met planned a copy each. Through ``_kh_query`` one request plans the statement, the others wait for that
plan, and it is kept. What a read answers, and inside a transaction the statement it runs, are unchanged.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from app.core.org_context import for_org
from app.services.graph_db.common.app_opens import cypher_app_level
from app.services.graph_db.common.org_scope import cypher_app_in_org
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

APP = {"id": "a1", "name": "Drive", "type": "Drive", "orgId": "o1"}
EXPLAIN = "CYPHER replan=skip EXPLAIN "


class Client:
    """Answers every read with ``rows``; an ``EXPLAIN`` answers nothing, as Neo4j does."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []

    async def execute_query(self, query: str, parameters: dict | None = None, txn_id: str | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
        self.calls.append({"query": query, "parameters": parameters or {}, "txn_id": txn_id, **kw})
        await asyncio.sleep(0)
        return [] if "EXPLAIN" in query or "queryJmx" in query else self.rows

    def statements(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if "queryJmx" not in c["query"]]


@pytest.fixture(autouse=True)
def _keeps_plans(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Neo4jProvider, "_KH_KEEP_PLANS", True)  # whatever NEO4J_KH_KEEP_PLANS was at import


def provider(rows: list[dict[str, Any]]) -> tuple[Neo4jProvider, Client]:
    p = object.__new__(Neo4jProvider)
    p.logger = logging.getLogger("test_access_reads_keep_plans")
    p.client = Client(rows)  # type: ignore[assignment]
    return p, p.client  # type: ignore[return-value]


async def _user_apps(p: Neo4jProvider, transaction: str | None = None) -> Any:  # noqa: ANN401
    return await Neo4jProvider.get_user_apps(p, "u1", transaction=transaction)


async def _gated_apps(p: Neo4jProvider, transaction: str | None = None) -> Any:  # noqa: ANN401
    return await Neo4jProvider.get_gated_apps(p, "u1", "o1", transaction=transaction)


async def _entity_access(p: Neo4jProvider, transaction: str | None = None) -> Any:  # noqa: ANN401
    return await Neo4jProvider.get_entity_access_context(p, "user-1", "o1", ["a1"], transaction, frozenset({"a9", "a8"}))


ENTITY_ROWS = [{"user_key": "u1", "apps": [{"id": "a1", "type": "Drive"}], "record_group_ids": ["g1", None]}]
ENTITY = {"user_key": "u1", "apps": [{"id": "a1", "type": "Drive"}], "record_group_ids": ["g1"]}
READS = pytest.mark.parametrize(("read", "rows", "answer"), [
    pytest.param(_entity_access, ENTITY_ROWS, ENTITY, id="entity-access"),
])


def _known(answer: Any, got: Any) -> bool:  # noqa: ANN401
    """``got`` is ``answer``; an app also may carry what ``_neo4j_to_arango_node`` adds to every node."""
    if isinstance(answer, list):
        return len(answer) == len(got) and all(a["_key"] == g["_key"] and a["name"] == g["name"] and a["type"] == g["type"] for a, g in zip(answer, got))
    return answer == got


@READS
@pytest.mark.asyncio
async def test_requests_that_meet_share_one_planning_and_the_next_one_plans_nothing(
    read: Callable[..., Awaitable[Any]], rows: list[dict[str, Any]], answer: Any,  # noqa: ANN401
) -> None:
    p, client = provider(rows)
    assert all(_known(answer, got) for got in await asyncio.gather(*(read(p) for _ in range(10))))
    planned = [c["query"] for c in client.statements() if c["query"].startswith(EXPLAIN)]
    ran = [c["query"] for c in client.statements() if not c["query"].startswith(EXPLAIN)]
    assert len(planned) == 1 and len(ran) == 10
    assert set(ran) == {planned[0].replace("EXPLAIN ", "", 1)}  # the plan is the one the reads run with

    client.calls.clear()
    assert _known(answer, await read(p))
    assert [c["query"] for c in client.statements()] == ran[:1]


@READS
@pytest.mark.asyncio
async def test_inside_a_transaction_the_read_runs_in_it_and_plans_nothing_apart(
    read: Callable[..., Awaitable[Any]], rows: list[dict[str, Any]], answer: Any,  # noqa: ANN401
) -> None:
    p, client = provider(rows)
    assert _known(answer, await read(p, "txn-1"))
    [call] = client.calls
    assert call["txn_id"] == "txn-1" and "CYPHER" not in call["query"]


# Answers both statements of the gated-apps read: the gate reads ``gatedApps``, the read of the Apps ``app``.
GATED_ROWS = [{"grantees": ["u1"], "gatedApps": ["a2", "a1", "a2", "gone"], "app": dict(APP)},
              {"app": {**APP, "id": "a2", "name": "Wiki"}}]


@pytest.mark.asyncio
async def test_the_gated_apps_are_read_with_the_plan_the_access_gate_already_has() -> None:
    p, client = provider(GATED_ROWS)
    await Neo4jProvider.get_knowledge_hub_access_context_v2(p, "u1", "o1")
    gate = client.statements()[-1]
    client.calls.clear()

    assert [a["_key"] for a in await _gated_apps(p)] == ["a2", "a1"]  # the gate's order, each App once
    first, planned, read = client.statements()
    assert first["query"] == gate["query"] and first["parameters"] == gate["parameters"]  # the same cached plan: nothing planned for it
    assert planned["query"].startswith(EXPLAIN) and "gateRel" not in planned["query"]  # only the short read of the Apps is new
    assert read["query"] == planned["query"].replace("EXPLAIN ", "", 1)
    assert cypher_app_in_org("app", "$org_id") in read["query"]
    assert read["parameters"] == {"org_id": "o1", p._KH_LISTS: {"app_ids": ["a2", "a1", "gone"]}}

    client.calls.clear()
    await _gated_apps(p)
    assert [c["query"] for c in client.statements()] == [first["query"], read["query"]]


@pytest.mark.asyncio
async def test_a_users_own_apps_are_read_with_the_plan_the_access_gate_already_has() -> None:
    p, client = provider([{**GATED_ROWS[0], "org_id": "o1"}, GATED_ROWS[1]])
    await _gated_apps(p)
    gated = [c for c in client.statements() if not c["query"].startswith(EXPLAIN)]
    client.calls.clear()
    assert [a["_key"] for a in await _user_apps(p)] == ["a2", "a1"]
    planned, org, *rest = client.statements()
    assert planned["query"].startswith(EXPLAIN) and "gateRel" not in planned["query"]  # only the read of the user's org is new
    assert org["query"] == planned["query"].replace("EXPLAIN ", "", 1) and org["parameters"] == {"user_key": "u1"}
    assert [(c["query"], c["parameters"]) for c in rest] == [(c["query"], c["parameters"]) for c in gated]


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [[], [{"org_id": None}], [{"org_id": ""}]], ids=["no-such-user", "no-org", "blank-org"])
async def test_a_user_of_no_org_has_no_apps_and_the_gate_is_not_asked(rows: list[dict[str, Any]]) -> None:
    p, client = provider(rows)
    assert await _user_apps(p, "txn-1") == []
    [call] = client.calls
    assert call["txn_id"] == "txn-1" and "gateRel" not in call["query"]


@pytest.mark.asyncio
async def test_requests_for_the_gated_apps_that_meet_plan_each_statement_once() -> None:
    p, client = provider(GATED_ROWS)
    answers = await asyncio.gather(*(_gated_apps(p) for _ in range(10)))
    assert all([a["_key"] for a in got] == ["a2", "a1"] for got in answers)
    planned = [c["query"] for c in client.statements() if c["query"].startswith(EXPLAIN)]
    assert len(planned) == len(set(planned)) == 2


@pytest.mark.asyncio
async def test_the_gated_apps_inside_a_transaction_are_read_in_it_and_plan_nothing_apart() -> None:
    p, client = provider(GATED_ROWS)
    assert [a["_key"] for a in await _gated_apps(p, "txn-1")] == ["a2", "a1"]
    assert len(client.calls) == 2
    assert all(c["txn_id"] == "txn-1" and "CYPHER" not in c["query"] for c in client.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [[], [{"grantees": [], "gatedApps": []}]], ids=["no-such-user", "no-app"])
async def test_a_user_who_passes_the_gate_for_no_app_has_no_apps_read(rows: list[dict[str, Any]]) -> None:
    p, client = provider(rows)
    assert await _gated_apps(p, "txn-1") == []
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_the_lists_of_the_entity_read_reach_the_statement_and_do_not_make_another_plan() -> None:
    p, client = provider(ENTITY_ROWS)
    await _entity_access(p)
    sent = client.statements()[-1]
    assert sent["parameters"][p._KH_LISTS] == {"source_ids": ["a1"], "exclude_app_ids": ["a8", "a9"]}
    assert "$source_ids" not in sent["query"] and "$exclude_app_ids" not in sent["query"]
    assert f"size(${p._KH_LISTS}.source_ids) = 0" in sent["query"]
    client.calls.clear()
    await Neo4jProvider.get_entity_access_context(p, "user-2", "o1")  # no named sources: lists of another size
    [again] = client.statements()
    assert again["query"] == sent["query"] and again["parameters"][p._KH_LISTS] == {"source_ids": [], "exclude_app_ids": []}


@pytest.mark.asyncio
async def test_a_failed_read_still_raises() -> None:
    p, client = provider([])

    async def fails(query: str, *_: object, **__: object) -> list[dict]:
        raise RuntimeError("graph down")

    client.execute_query = fails  # type: ignore[method-assign]
    for read in (_user_apps, _gated_apps, _entity_access):
        with pytest.raises(RuntimeError, match="graph down"):
            await read(p)


@pytest.mark.asyncio
async def test_a_search_of_one_connector_plans_its_seed_read_once_whatever_the_search_filters_on() -> None:
    p, client = provider([{"seeds": [], "userKey": "u1", "appWide": False}])
    search = Neo4jProvider._get_virtual_ids_for_connector
    await asyncio.gather(*(search(p, "user-1", "o1", "c1", raise_on_error=True, virtual_record_ids=["v1"]) for _ in range(3)))
    planned = [c for c in client.statements() if c["query"].startswith(EXPLAIN)]
    assert len(planned) == 1 and "AS seeds" in planned[0]["query"]
    assert planned[0]["parameters"] == {
        "userId": "user-1", "orgId": "o1", "connectorId": "c1",
        p._KH_LISTS: {"orgShareTypes": planned[0]["parameters"][p._KH_LISTS]["orgShareTypes"]}}
    assert cypher_app_level("app") in planned[0]["query"]  # written into the statement, so not a parameter of it

    client.calls.clear()
    await search(p, "user-1", "o1", "c2", {"departments": ["d1"]}, {"source_created_after": 1}, raise_on_error=True, virtual_record_ids=["v1"])
    [seed] = client.statements()  # a filter and a date bound are not the seed read's: the same plan serves it
    assert seed["query"] == planned[0]["query"].replace("EXPLAIN ", "", 1)


@pytest.mark.asyncio
async def test_after_the_warm_up_the_first_search_of_a_connector_plans_nothing() -> None:
    org, user, connector = "0" * 24, "1" * 24, "2" * 36
    p, client = provider([])  # the warm-up asks about a user nobody is
    with for_org(org, job="test"):
        await p.warm_search_plans(org)
    planned, ran = client.statements()
    assert planned["query"].startswith(EXPLAIN) and ran["query"] == planned["query"].replace("EXPLAIN ", "", 1)

    client.calls.clear()
    await Neo4jProvider._get_virtual_ids_for_connector(p, user, org, connector, raise_on_error=True)
    [seed] = client.statements()
    assert seed["query"] == ran["query"]
    # The plan cache tells the size of each string apart as well, so the warm-up's ids are as long as real ones.
    assert p._kh_plan_key("", seed["parameters"]) == p._kh_plan_key("", planned["parameters"])
    assert {planned["parameters"][k] for k in ("userId", "connectorId")}.isdisjoint({user, connector})
