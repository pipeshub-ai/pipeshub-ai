"""The test graph providers leave records in the trash out of what they return, unless asked for them.

A record a sync removed keeps its node, edges and content until the purge. A lookup that returned it would say
"still there" about an item nobody can reach, and a count would miss a live record wrongly sent to the trash. A
deleted connector is the opposite case: it must leave nothing, its trash included.
"""

from __future__ import annotations

import re
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services.graph_db.common.record_visibility import aql_live_record, cypher_live_record
# Module imports: a class named Test* in this namespace would be collected as a test.
from helper.arango_test_provider import test_arango_provider as arango
from helper.neo4j_integration import test_neo4j_provider as neo4j

pytestmark = pytest.mark.unit

CID = "conn-1"
CALLS: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = [
    ("count_records", (), {}),
    ("count_records", (), {"scoped": True}),
    ("fetch_record_paths", (), {}),
    ("fetch_record_names", (), {}),
    ("fetch_record_external_ids", (), {}),
    ("get_record_by_name", ("plan.txt",), {}),
    ("record_path_or_name_contains", ("plan",), {}),
    ("record_name_path_contains", ("plan.txt", "reports/"), {}),
    ("get_record_parent_path", ("plan.txt",), {}),
    ("fetch_records_by_type", ("FILE",), {}),
    ("fetch_records_by_type", ("FILE",), {"scoped": True}),
    ("count_records_by_type", ("FILE",), {}),
    ("count_records_by_type", ("FILE",), {"scoped": True}),
    ("get_typed_record_by_external_id", ("ext-1",), {}),
]
each_call = pytest.mark.parametrize("method,args,kwargs", CALLS, ids=[f"{m}{'-scoped' if k else ''}" for m, _, k in CALLS])


def _neo4j(rows: list[dict[str, Any]]) -> neo4j.TestNeo4jProvider:
    provider = object.__new__(neo4j.TestNeo4jProvider)
    provider.client = AsyncMock()
    provider.client.execute_query.return_value = rows
    return provider


def _arango(rows: list[Any]) -> arango.TestArangoHTTPProvider:
    provider = object.__new__(arango.TestArangoHTTPProvider)
    provider.http_client = AsyncMock()
    provider.http_client.execute_aql.return_value = rows
    return provider


@each_call
async def test_neo4j_returns_live_records_unless_the_trash_is_asked_for(method: str, args: tuple, kwargs: dict) -> None:
    provider = _neo4j([])
    await getattr(provider, method)(CID, *args, **kwargs)
    await getattr(provider, method)(CID, *args, include_trashed=True, **kwargs)

    (live, params), (everything, _) = [c.args for c in provider.client.execute_query.await_args_list]
    assert cypher_live_record("r") in live
    assert "isDeleted" not in everything
    assert set(re.findall(r"\$(\w+)", live)) == set(re.findall(r"\$(\w+)", everything)) == set(params)


@each_call
async def test_arango_returns_live_records_unless_the_trash_is_asked_for(method: str, args: tuple, kwargs: dict) -> None:
    provider = _arango([])
    await getattr(provider, method)(CID, *args, **kwargs)
    await getattr(provider, method)(CID, *args, include_trashed=True, **kwargs)

    (live, binds), (everything, _) = [c.args for c in provider.http_client.execute_aql.await_args_list]
    assert aql_live_record("r") in live
    assert "isDeleted" not in everything
    assert set(re.findall(r"@(\w+)", live)) == set(re.findall(r"@(\w+)", everything)) == set(binds)
    # The first match is taken, so a trashed twin must be out before the LIMIT.
    if "LIMIT" in live:
        assert live.index("isDeleted") < live.index("LIMIT")


async def test_a_deleted_connector_is_checked_for_what_it_left_in_the_trash_too() -> None:
    on_neo4j = _neo4j([{"c": 0}])
    assert set((await on_neo4j.graph_summary(CID)).values()) == {0}
    queries = [c.args[0] for c in on_neo4j.client.execute_query.await_args_list]
    assert any("count(DISTINCT r)" in q for q in queries) and not [q for q in queries if "isDeleted" in q]

    on_arango = _arango([])
    assert set((await on_arango.graph_summary(CID)).values()) == {0}
    queries = [c.args[0] for c in on_arango.http_client.execute_aql.await_args_list]
    assert any("FOR r IN records" in q for q in queries) and not [q for q in queries if "isDeleted" in q]


async def test_the_names_of_live_groups_leave_out_the_ones_gone_at_the_source() -> None:
    """A group kept only for its records in the trash is marked, and one a full sync dropped has no edge to the App."""
    on_neo4j = _neo4j([])
    await on_neo4j.fetch_record_group_names(CID)
    await on_neo4j.fetch_record_group_names(CID, live_only=True)
    every, live = [c.args[0] for c in on_neo4j.client.execute_query.await_args_list]
    assert "isDeletedAtSource" not in every and "BELONGS_TO" not in every
    assert "NOT coalesce(g.isDeletedAtSource, false)" in live and "(g)-[:BELONGS_TO]->(:App)" in live

    on_arango = _arango([])
    await on_arango.fetch_record_group_names(CID)
    await on_arango.fetch_record_group_names(CID, live_only=True)
    every, live = [c.args[0] for c in on_arango.http_client.execute_aql.await_args_list]
    assert "isDeletedAtSource" not in every and "OUTBOUND" not in every
    assert "FILTER g.isDeletedAtSource != true" in live and "OUTBOUND g" in live
