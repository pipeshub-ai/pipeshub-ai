"""The collection grant writer and the collection write gate hold to the collection's organization, on both graph engines (no database).

The real-graph cases are ``tests/integration/graph_permissions/test_kb_permission_org_scope.py``; these pin the writer's decisions with the
store mocked: a team of another organization, a missing collection or one with no organization is written nowhere, and an organization
bound to the request that is not the collection's refuses the write.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.org_context import OrgContext, bind
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

pytestmark = pytest.mark.asyncio


def _neo4j(rows: list[dict]) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = MagicMock()
    p.client.execute_query = AsyncMock(return_value=rows)
    p.batch_create_edges = AsyncMock()
    return p


def _arango(rows: list[dict]) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(), config_service=MagicMock())
    p.execute_query = AsyncMock(return_value=rows)
    p.batch_create_edges = AsyncMock()
    return p


ENGINES = pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])


def _written(p) -> list[str]:
    return [e["from_id"] for call in p.batch_create_edges.await_args_list for e in call.args[0] if e["type"] == "TEAM"]


@ENGINES
async def test_only_the_teams_the_store_found_in_the_collections_org_are_granted(make) -> None:
    p = make([{"kb_org": "org-1", "team_ids": ["ta"]}])
    result = await p.create_kb_permissions("kb", "u", [], ["ta", "tb", "missing"], "READER")
    assert result["grantedTeams"] == ["ta"] and result["grantedCount"] == 1
    assert _written(p) == ["ta"]


@ENGINES
@pytest.mark.parametrize("rows", [[], [{"kb_org": None, "team_ids": ["ta"]}], [{"kb_org": "", "team_ids": ["ta"]}]],
                         ids=["no-collection", "no-org", "empty-org"])
async def test_a_missing_collection_or_one_with_no_org_is_written_nowhere(make, rows: list[dict]) -> None:
    p = make(rows)
    result = await p.create_kb_permissions("kb", "u", ["u2"], ["ta"], "READER")
    assert result["success"] is True and result["grantedCount"] == 0 and result["grantedTeams"] == [] and result["grantedUsers"] == []
    p.batch_create_edges.assert_not_awaited()


@ENGINES
async def test_a_request_of_another_org_is_refused_and_its_own_is_not(make) -> None:
    rows = [{"kb_org": "org-1", "team_ids": ["ta"]}]
    with bind(OrgContext("org-2", None, "job", "job:t", "t")):
        other = make(rows)
        assert (await other.create_kb_permissions("kb", "u", [], ["ta"], "READER"))["grantedTeams"] == []
        other.batch_create_edges.assert_not_awaited()
    with bind(OrgContext("org-1", None, "job", "job:t", "t")):
        own = make(rows)
        assert (await own.create_kb_permissions("kb", "u", [], ["ta"], "READER"))["grantedTeams"] == ["ta"]


async def test_the_team_hop_of_the_write_gate_names_the_orgs_of_the_team_the_collection_and_the_user() -> None:
    p = _neo4j([])
    await p.get_user_kb_permission("kb", "u", org_id="org-1")
    query = p.client.execute_query.await_args.args[0]
    assert "team.orgId = kb.orgId AND u.orgId = kb.orgId" in query
    a = _arango([])
    a.http_client = MagicMock()
    a.http_client.execute_aql = AsyncMock(return_value=[])
    await a.get_user_kb_permission("kb", "u", org_id="org-1")
    aql = a.http_client.execute_aql.await_args.args[0]
    assert "org_team_doc.orgId == kb_doc.orgId AND org_user_doc.orgId == kb_doc.orgId" in aql and "kb_doc.orgId != null" in aql
