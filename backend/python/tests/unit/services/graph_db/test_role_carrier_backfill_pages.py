"""The role carrier backfill reads one bounded page of a connector's records per call, from the cursor the
connector's node keeps, on both stores with mocked clients. tests/integration/graph_db/
test_record_query_real_backends.py runs it against servers."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider


def _neo4j(*results: list) -> Neo4jProvider:
    p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    p.client = AsyncMock()
    p.client.execute_query = AsyncMock(side_effect=list(results))
    return p


def _arango(*results: list) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.http_client = AsyncMock()
    p.http_client.execute_aql = AsyncMock(side_effect=list(results))
    return p


class TestNeo4j:
    async def test_a_first_page_reads_from_the_start_and_stops_at_the_limit(self) -> None:
        p = _neo4j([{"after": None, "done": None}], [{"done": False}])
        assert await p.backfill_role_carriers("org", "app", limit=50) is False
        page = p.client.execute_query.await_args_list[1]
        assert "LIMIT $limit" in page.args[0] and "r.id > $after" not in page.args[0]
        assert page.kwargs["parameters"]["limit"] == 50
        assert "a.roleCarriersAfter = CASE WHEN done THEN null ELSE last_id END" in page.args[0]

    async def test_a_later_page_resumes_after_the_saved_cursor(self) -> None:
        p = _neo4j([{"after": "r-0400", "done": None}], [{"done": True}])
        assert await p.backfill_role_carriers("org", "app") is True
        page = p.client.execute_query.await_args_list[1]
        assert "r.id > $after" in page.args[0] and page.kwargs["parameters"]["after"] == "r-0400"

    @pytest.mark.parametrize("cursor", [[{"after": None, "done": True}], []], ids=["exact", "no-node"])
    async def test_nothing_is_read_once_the_set_is_exact_or_without_a_node(self, cursor: list) -> None:
        p = _neo4j(cursor)
        assert await p.backfill_role_carriers("org", "app") is True
        assert p.client.execute_query.await_count == 1


    async def test_only_the_orgs_own_apps_are_read_or_marked(self) -> None:
        p = _neo4j([{"after": None, "done": None}], [{"done": True}], [])
        await p.backfill_role_carriers("org", "app")
        await p.get_role_carriers("org", ["app"])
        for call in p.client.execute_query.await_args_list:
            assert "a.orgId = $org_id" in call.args[0] and "ORG_APP_RELATION" in call.args[0]
            assert call.kwargs["parameters"]["org_id"] == "org"


class TestArango:
    async def test_a_first_page_reads_from_the_start_and_stops_at_the_limit(self) -> None:
        p = _arango([{"after": None, "done": False}], [False])
        assert await p.backfill_role_carriers("org", "app", limit=50) is False
        page = p.http_client.execute_aql.await_args_list[1]
        assert "LIMIT @limit" in page.args[0] and "@after" not in page.args[0]
        assert page.args[1]["limit"] == 50 and "after" not in page.args[1]

    async def test_a_later_page_resumes_after_the_saved_cursor(self) -> None:
        p = _arango([{"after": "r-0400", "done": False}], [True])
        assert await p.backfill_role_carriers("org", "app") is True
        page = p.http_client.execute_aql.await_args_list[1]
        assert "r._key > @after" in page.args[0] and page.args[1]["after"] == "r-0400"

    @pytest.mark.parametrize("cursor", [[{"after": None, "done": True}], []], ids=["exact", "no-node"])
    async def test_nothing_is_read_once_the_set_is_exact_or_without_a_node(self, cursor: list) -> None:
        p = _arango(cursor)
        assert await p.backfill_role_carriers("org", "app") is True
        assert p.http_client.execute_aql.await_count == 1

    async def test_only_the_orgs_own_apps_are_read_or_marked(self) -> None:
        p = _arango([{"after": None, "done": False}], [True], [])
        await p.backfill_role_carriers("org", "app")
        await p.get_role_carriers("org", ["app"])
        for call in p.http_client.execute_aql.await_args_list:
            assert "a.orgId == @org_id" in call.args[0] and "orgAppRelation" in call.args[0]
            assert call.args[1]["org_id"] == "org"
