"""The statements get_linked_records sends: a chat turn's dates are bounds in the read, after the org and deletion
conditions and before the cut, passed as bound values; without dates the statement and its values are the undated ones."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

UNDATED_VALUES = {"record_id", "org_id", "relation_types"}
DATED = {"created_at": {"gte": 10, "lte": 20}, "updated_at": {"gte": 15}}
BOUNDS = {"linked_created_gte": 10, "linked_created_lte": 20, "linked_updated_gte": 15}


def _stub(provider: object) -> None:
    provider.check_access = AsyncMock(side_effect=lambda _u, _o, node_ids=(), **_k: MagicMock(node_ids=set(node_ids)))
    provider._with_readable_children = AsyncMock(side_effect=lambda items, *_a: items)


async def _arango(**dates: dict) -> tuple[str, dict]:
    p = ArangoHTTPProvider(MagicMock(), MagicMock())
    p.http_client = MagicMock()
    p.http_client.execute_aql = AsyncMock(return_value=[{"id": "b"}])
    _stub(p)
    assert [i["id"] for i in await p.get_linked_records("a", "org-1", "u", ["LINKED_TO"], **dates)] == ["b"]
    return p.http_client.execute_aql.call_args.args[0], p.http_client.execute_aql.call_args.kwargs["bind_vars"]


async def _neo4j(**dates: dict) -> tuple[str, dict]:
    p = Neo4jProvider.__new__(Neo4jProvider)
    p.logger = MagicMock()
    p.client = MagicMock()
    p.client.execute_query = AsyncMock(return_value=[{"item": {"id": "b"}}])
    _stub(p)
    assert [i["id"] for i in await p.get_linked_records("a", "org-1", "u", ["LINKED_TO"], **dates)] == ["b"]
    return p.client.execute_query.call_args.args[0], p.client.execute_query.call_args.kwargs["parameters"]


@pytest.mark.asyncio
async def test_arango_bounds_the_links_in_the_traversal_after_the_org_and_before_the_cut() -> None:
    aql, values = await _arango(**DATED)
    assert values == {"record_id": "a", "org_id": "org-1", "relation_types": ["LINKED_TO"], **BOUNDS}
    org, cut = aql.index("v.orgId == @org_id AND v.isDeleted != true"), aql.index("LIMIT 500")
    for label, key, op in (("created", "gte", ">="), ("created", "lte", "<="), ("updated", "gte", ">=")):
        at = aql.index(f"{op} @linked_{label}_{key}")
        assert org < at < cut, (label, key)
        assert aql[org:at].count("AND") >= 1
    assert "@linked_updated_lte" not in aql


@pytest.mark.asyncio
async def test_neo4j_bounds_the_links_in_the_match_after_the_org_and_before_the_cut() -> None:
    cypher, values = await _neo4j(**DATED)
    assert values == {"record_id": "a", "org_id": "org-1", "relation_types": ["LINKED_TO"], **BOUNDS}
    org, cut = cypher.index("(v.isDeleted IS NULL OR v.isDeleted = false)"), cypher.index("LIMIT 500")
    for label, key, op in (("created", "gte", ">="), ("created", "lte", "<="), ("updated", "gte", ">=")):
        assert org < cypher.index(f"{op} $linked_{label}_{key}") < cut, (label, key)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_arango, _neo4j], ids=["arango", "neo4j"])
async def test_without_dates_the_statement_is_the_undated_one(read) -> None:
    undated, values = await read()
    assert set(values) == UNDATED_VALUES and "linked_" not in undated
    dated, _ = await read(**DATED)
    # The dated statement is the undated one with only the bound lines added.
    kept = "\n".join(line for line in dated.split("\n") if "linked_" not in line)
    assert kept == undated
    for empty in ({"created_at": None}, {"created_at": {}, "updated_at": {"gte": None}}):
        assert await read(**empty) == (undated, values), empty
