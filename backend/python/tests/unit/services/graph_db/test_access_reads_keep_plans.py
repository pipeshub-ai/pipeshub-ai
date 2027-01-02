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

from app.services.graph_db.common.app_opens import cypher_app_level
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


APPS_ROWS = [{"app": dict(APP)}, {"app": None}]
APPS = [{**{k: v for k, v in APP.items() if k != "id"}, "_key": "a1", "id": "a1"}]
ENTITY_ROWS = [{"user_key": "u1", "apps": [{"id": "a1", "type": "Drive"}], "record_group_ids": ["g1", None]}]
ENTITY = {"user_key": "u1", "apps": [{"id": "a1", "type": "Drive"}], "record_group_ids": ["g1"]}
READS = pytest.mark.parametrize(("read", "rows", "answer"), [
    pytest.param(_user_apps, APPS_ROWS, APPS, id="user-apps"),
    pytest.param(_gated_apps, APPS_ROWS, APPS, id="gated-apps"),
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


class OpenClient(Client):
    """Answers the reads of a record open that go through the client: the user, the access paths and the labels."""

    async def execute_query(self, query: str, parameters: dict | None = None, txn_id: str | None = None, **kw: Any) -> list[dict]:  # noqa: ANN401
        rows = await super().execute_query(query, parameters, txn_id, **kw)
        if "RETURN allAccess" in query:
            return rows
        return [{"u": {"id": "u1", "userId": "user-1"}}] if "RETURN u LIMIT 1" in query else []

    def path_reads(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if "RETURN allAccess" in c["query"]]


def _opening(monkeypatch: pytest.MonkeyPatch, apps: list[str]) -> tuple[Neo4jProvider, OpenClient]:
    """A provider whose access check admits the record, so that an open reaches the statement that names the access paths."""
    from app.services.graph_db.interface.graph_db_provider import AccessCheck

    p, _ = provider([])
    collection = {"id": "kb1", "name": "Handbook", "orgId": "o1"}
    client = OpenClient([{"allAccess": [{"type": "KNOWLEDGE_BASE", "source": collection, "role": "WRITER", "folder": None}]}])
    p.client = client  # type: ignore[assignment]

    async def gate(*_: object, **__: object) -> dict[str, list[str]]:
        return {"grantee_ids": ["u1"], "gated_app_ids": apps}

    async def document(*_: object, **__: object) -> dict[str, Any]:
        return {"_key": "r1", "orgId": "o1", "origin": "UPLOAD", "recordType": "OTHERS", "recordName": "note"}

    async def admitted(*_: object, **__: object) -> AccessCheck:
        return AccessCheck(node_ids=frozenset({"r1"}))

    monkeypatch.setattr(p, "get_knowledge_hub_access_context_v2", gate)
    monkeypatch.setattr(p, "get_document", document)
    monkeypatch.setattr(p, "check_access", admitted)
    return p, client


async def _open(p: Neo4jProvider, transaction: str | None = None) -> None:
    details = await Neo4jProvider.check_record_access_with_details(p, "user-1", "o1", "r1", transaction)
    assert details is not None
    assert details["knowledgeBase"] == {"id": "kb1", "name": "Handbook", "orgId": "o1"}
    assert [(a["accessType"], a["relationship"]) for a in details["permissions"]] == [("KNOWLEDGE_BASE", "WRITER")]


@pytest.mark.asyncio
async def test_record_opens_that_meet_share_one_planning_of_the_access_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    apps = ["a1"]
    p, client = _opening(monkeypatch, apps)
    await asyncio.gather(*(_open(p) for _ in range(5)))
    planned = [c for c in client.path_reads() if c["query"].startswith(EXPLAIN)]
    ran = [c for c in client.path_reads() if not c["query"].startswith(EXPLAIN)]
    assert len(planned) == 1 and len(ran) == 5
    assert {c["query"] for c in ran} == {planned[0]["query"].replace("EXPLAIN ", "", 1)}
    assert ran[0]["parameters"][p._KH_LISTS]["user_apps_ids"] == ["a1"]

    client.calls.clear()
    apps.append("a2")  # an app list of another size is served by the same plan
    await _open(p)
    [again] = client.path_reads()
    assert again["query"] == ran[0]["query"]
    assert again["parameters"][p._KH_LISTS]["user_apps_ids"] == ["a1", "a2"]


@pytest.mark.asyncio
async def test_a_record_open_inside_a_transaction_reads_the_access_paths_in_it(monkeypatch: pytest.MonkeyPatch) -> None:
    p, client = _opening(monkeypatch, ["a1"])
    await _open(p, "txn-1")
    [call] = client.path_reads()
    assert call["txn_id"] == "txn-1" and "CYPHER" not in call["query"]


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
