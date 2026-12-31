"""The per-connector search map names what check_access's declared arm admits, in both graph providers.

check_access admits a record that belongs to a group at or below a RECORD_GROUP_LEVEL group of its connector the user is granted or
reaches from the App, with no inheritance edge to the record. ``_get_virtual_ids_for_connector`` walked inheritance edges only, so record
rows and search never had such a record as a candidate. Each test runs the real provider method against a stubbed driver that answers by
the statement it is sent: the walk finds nothing, the connector holds a declared group, and one record belongs to it. Behaviour on real
stores is in tests/integration/graph_db/test_declared_scope_listing_real_backends.py and postgres/test_declared_scope_listing.py.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.dated_scope import ReadBudgetExceeded
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

ACCESS = {"grantee_ids": ["u"], "gated_app_ids": ["app"], "by_connector": {"app": ["dec"]}}


class _Arango:
    """Answers the walk with the declared mark only, the declared groups with ``dec``, nothing below it, and one member."""

    def __init__(self, *, marked: bool = True) -> None:
        self.marked = marked
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, query: str, bind_vars: dict[str, Any] | None = None, *_: object, **__: object) -> list:
        self.calls.append((query, dict(bind_vars or {})))
        if "LET declaredHere" in query:
            return [{"khDeclaredHere": True, "appWide": False, "userKey": "u"}] if self.marked else []
        if 'kh_d.permissionModel == "RECORD_GROUP_LEVEL"' in query:
            return ["recordGroups/dec"]
        if "FOR kh_p IN @frontier" in query:
            return []
        if "@declaredScope" in query:
            return [{"virtualRecordId": "v1", "recordId": "r1"}]
        raise AssertionError(f"unexpected statement: {query[:200]}")


def _arango(driver: _Arango) -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = MagicMock()
    provider.execute_query = driver
    provider.get_knowledge_hub_access_v3 = AsyncMock(return_value=ACCESS)
    return provider


class _Neo4j:
    def __init__(self, *, declared: bool = True) -> None:
        self.declared = declared
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, query: str, parameters: dict[str, Any] | None = None, *_: object, **__: object) -> list:
        self.calls.append((query, dict(parameters or {})))
        if "AS declaredHere" in query:
            return [{"seeds": [], "userKey": "u", "appWide": False, "declaredHere": self.declared}]
        if "MATCH (kh_p)-[kh_h:NODE_RELATION]->(kh_c:RecordGroup)" in query:
            return []
        if "<-[:BELONGS_TO]-(r:Record)" in query:
            return [{"p": ["v1", "r1"]}]
        if "kh_dg.id IN $declaredScope" in query:
            return [{"virtualId": "v1", "recordId": "r1"}]
        raise AssertionError(f"unexpected statement: {query[:200]}")


def _roots_reads(provider: Neo4jProvider) -> list[Any]:
    """The kept-plan reads of the declared groups themselves (``_declared_scope``), not the seed read, which takes the same path."""
    return [c for c in provider._kh_query.await_args_list if "AS roots" in c.args[0]]


def _neo4j(driver: _Neo4j) -> Neo4jProvider:
    provider = Neo4jProvider(MagicMock(), MagicMock(), accessible_records_cache=None)
    provider.client = MagicMock()
    provider.client.execute_query = driver

    async def kept_plan(query: str, parameters: dict[str, Any] | None = None, **_: object) -> list:
        if "AS roots" in query:
            return [{"roots": ["dec"]}]
        return await driver(query, parameters)

    provider._kh_query = AsyncMock(side_effect=kept_plan)
    provider.get_knowledge_hub_access_v3 = AsyncMock(return_value=ACCESS)
    return provider


@pytest.mark.asyncio
async def test_arango_lists_a_member_of_a_declared_group_no_inheritance_reaches() -> None:
    driver = _Arango()
    got = await _arango(driver)._get_virtual_ids_for_connector("uid", "org", "app", raise_on_error=True)
    assert got == {"v1": "r1"}
    members = next((q, b) for q, b in driver.calls if "@declaredScope" in q)
    # the read's own filters on the member, and only the bind variables the statement names (ArangoDB refuses any other)
    assert "record.connectorId == @connectorId" in members[0] and "@completedStatus" in members[0]
    assert members[1]["declaredScope"] == ["recordGroups/dec"] and members[1]["connectorId"] == "app"
    assert "@users" not in members[1] and "appLevel" not in members[1]


@pytest.mark.asyncio
async def test_arango_pinned_read_lists_the_member_by_its_virtual_record_id() -> None:
    driver = _Arango()
    provider = _arango(driver)
    provider._records_index_hint = AsyncMock(return_value="")
    got = await provider._get_virtual_ids_for_connector("uid", "org", "app", raise_on_error=True, virtual_record_ids=["v1"])
    assert got == {"v1": "r1"}
    members = next(b for q, b in driver.calls if "@declaredScope" in q)
    assert members["vrids"] == ["v1"]


@pytest.mark.asyncio
async def test_arango_reads_no_declared_scope_where_the_walk_saw_no_declared_group() -> None:
    driver = _Arango(marked=False)
    provider = _arango(driver)
    assert await provider._get_virtual_ids_for_connector("uid", "org", "app", raise_on_error=True) == {}
    assert len(driver.calls) == 1
    provider.get_knowledge_hub_access_v3.assert_not_awaited()


@pytest.mark.asyncio
async def test_arango_declared_scope_is_empty_outside_the_connector_gate() -> None:
    driver = _Arango()
    provider = _arango(driver)
    provider.get_knowledge_hub_access_v3 = AsyncMock(return_value={**ACCESS, "gated_app_ids": []})
    assert await provider._declared_scope("u", "org", "app") == []
    assert driver.calls == []


@pytest.mark.asyncio
async def test_neo4j_lists_a_member_of_a_declared_group_no_inheritance_reaches() -> None:
    driver = _Neo4j()
    provider = _neo4j(driver)
    got = await provider._get_virtual_ids_for_connector("uid", "org", "app", raise_on_error=True)
    assert got == {"v1": "r1"}
    members = next((q, p) for q, p in driver.calls if "<-[:BELONGS_TO]-(r:Record)" in q)
    assert "r.connectorId = $connectorId" in members[0] and members[1]["groups"] == ["dec"]
    [roots] = _roots_reads(provider)
    assert "dg.id IN $grantedIds" in roots.args[0] and roots.kwargs["parameters"]["grantedIds"] == ["dec"]


@pytest.mark.asyncio
async def test_neo4j_reads_no_declared_scope_where_the_seed_read_saw_no_declared_group() -> None:
    driver = _Neo4j(declared=False)
    provider = _neo4j(driver)
    assert await provider._get_virtual_ids_for_connector("uid", "org", "app", raise_on_error=True) == {}
    provider.get_knowledge_hub_access_v3.assert_not_awaited()
    assert _roots_reads(provider) == []
    assert ["AS declaredHere" in q for q, _ in driver.calls] == [True]      # the seed read, and nothing after it


@pytest.mark.asyncio
async def test_neo4j_pinned_read_lists_the_member_by_its_virtual_record_id() -> None:
    driver = _Neo4j()
    got = await _neo4j(driver)._get_virtual_ids_for_connector("uid", "org", "app", raise_on_error=True, virtual_record_ids=["v1"])
    assert got == {"v1": "r1"}
    pinned = next(p for q, p in driver.calls if "kh_dg.id IN $declaredScope" in q)
    assert pinned["vrids"] == ["v1"] and pinned["declaredScope"] == ["dec"]


class _ArangoBoth(_Arango):
    """The walk and the declared arm each answer up to the limit, and both name r1."""

    async def __call__(self, query: str, bind_vars: dict[str, Any] | None = None, *_: object, **__: object) -> list:
        if "LET declaredHere" in query:
            self.calls.append((query, dict(bind_vars or {})))
            walk = [{"virtualRecordId": "v1", "recordId": "r1", "appWide": False}, {"virtualRecordId": "v2", "recordId": "r2", "appWide": False}]
            return [*walk, {"khDeclaredHere": True, "appWide": False, "userKey": "u"}]
        if "@declaredScope" in query:
            self.calls.append((query, dict(bind_vars or {})))
            return [{"virtualRecordId": "v1", "recordId": "r1"}, {"virtualRecordId": "v3", "recordId": "r3"}]
        return await super().__call__(query, bind_vars)


@pytest.mark.asyncio
async def test_arango_bounded_dated_read_answers_at_most_the_limit_once_per_record() -> None:
    rows = await _arango(_ArangoBoth())._get_virtual_ids_for_connector(
        "uid", "org", "app", raise_on_error=True, with_dates=True, limit=2)
    assert [(r.virtual_id, r.record_id) for r in rows] == [("v1", "r1"), ("v2", "r2")]


@pytest.mark.asyncio
async def test_arango_unbounded_dated_read_names_a_record_both_arms_reach_once() -> None:
    rows = await _arango(_ArangoBoth())._get_virtual_ids_for_connector("uid", "org", "app", raise_on_error=True, with_dates=True)
    assert [(r.virtual_id, r.record_id) for r in rows] == [("v1", "r1"), ("v2", "r2"), ("v3", "r3")]


class _ArangoRepeated(_Arango):
    """The declared arm is cut at the limit by three memberships of one record (it sits in three declared groups)."""

    async def __call__(self, query: str, bind_vars: dict[str, Any] | None = None, *_: object, **__: object) -> list:
        if "@declaredScope" in query and "@vrids" not in query:
            self.calls.append((query, dict(bind_vars or {})))
            return [{"virtualRecordId": "v1", "recordId": "r1"}] * 3
        return await super().__call__(query, bind_vars)


@pytest.mark.asyncio
async def test_arango_bounded_read_cut_by_repeated_memberships_is_incomplete_not_short() -> None:
    with pytest.raises(ReadBudgetExceeded):
        await _arango(_ArangoRepeated())._get_virtual_ids_for_connector(
            "uid", "org", "app", raise_on_error=True, with_dates=True, limit=3)


@pytest.mark.asyncio
async def test_arango_bounded_read_under_its_limit_answers_its_rows() -> None:
    rows = await _arango(_Arango())._get_virtual_ids_for_connector("uid", "org", "app", raise_on_error=True, with_dates=True, limit=3)
    assert [(r.virtual_id, r.record_id) for r in rows] == [("v1", "r1")]
