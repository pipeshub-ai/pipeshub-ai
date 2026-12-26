"""The connector lists are scoped to the caller's organization on both graph backends.

Both listing queries accepted ``org_id`` and then ignored it, so an admin's team
list held every team connector in the database, other organizations' included.
The org-to-app edge is the boundary, because connector apps created before
August 2026 carry no ``orgId`` property.
"""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import (
    ArangoHTTPProvider,
    _aql_access_limit_filter,
    _aql_access_limit_user,
)
from app.services.graph_db.common.org_scope import (
    aql_app_in_org,
    cypher_app_in_org,
)
from app.services.graph_db.neo4j.neo4j_provider import (
    Neo4jProvider,
    _cypher_access_limit_keeps,
)

ORG = "org-acme"
NEO4J_ORG_PREDICATE = "EXISTS { MATCH (:Organization {id: $org_id})-[:ORG_APP_RELATION]->(doc) }"
ARANGO_ORG_PREDICATE = "FILTER e._to == doc._id AND e._from == @org_handle"
# An app whose orgId names another org, or that names none and that several orgs link, is in no list.
NEO4J_OWN_APP = cypher_app_in_org("doc", "$org_id")
ARANGO_OWN_APP = "FILTER " + aql_app_in_org("doc", "@org_id")

LISTING_CALLS = [
    pytest.param({}, id="no-scope"),
    pytest.param({"scope": "team", "is_admin": True}, id="team-admin"),
    pytest.param({"scope": "personal"}, id="personal"),
    pytest.param({"scope": "team", "is_admin": False}, id="team-member"),
]


@pytest.fixture
def neo4j_provider() -> Neo4jProvider:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    provider.client.execute_query = AsyncMock(side_effect=[[{"total": 0}], []])
    provider._get_user_accessible_team_app_ids = AsyncMock(return_value=["app-1"])
    return provider


@pytest.fixture
def arango_provider() -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(spec=logging.Logger), AsyncMock())
    provider.http_client = AsyncMock()
    provider.execute_query = AsyncMock(side_effect=[[0], []])
    provider._get_user_accessible_team_app_keys = AsyncMock(return_value=["app-1"])
    return provider


class TestNeo4jConnectorListsAreOrgScoped:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("kwargs", LISTING_CALLS)
    async def test_count_and_page_both_require_the_callers_org_edge(
        self, neo4j_provider: Neo4jProvider, kwargs: dict
    ) -> None:
        await neo4j_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id=ORG, user_id="user-1", **kwargs,
        )

        calls = neo4j_provider.client.execute_query.await_args_list
        assert len(calls) == 2
        for call in calls:
            assert NEO4J_ORG_PREDICATE in call.args[0]
            assert NEO4J_OWN_APP in call.args[0]
            assert call.kwargs["parameters"]["org_id"] == ORG

    @pytest.mark.asyncio
    async def test_user_connector_instances_require_the_callers_org_edge(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider.get_user_connector_instances(
            collection="apps", user_id="user-1", org_id=ORG,
            team_scope="team", personal_scope="personal",
        )

        call = neo4j_provider.client.execute_query.await_args
        assert NEO4J_ORG_PREDICATE.replace("(doc)", "(n)") in call.args[0]
        assert cypher_app_in_org("n", "$org_id") in call.args[0]
        assert call.kwargs["parameters"]["org_id"] == ORG


class TestArangoConnectorListsAreOrgScoped:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("kwargs", LISTING_CALLS)
    async def test_count_and_page_both_require_the_callers_org_edge(
        self, arango_provider: ArangoHTTPProvider, kwargs: dict
    ) -> None:
        await arango_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id=ORG, user_id="user-1", **kwargs,
        )

        calls = arango_provider.execute_query.await_args_list
        assert len(calls) == 2
        for call in calls:
            assert ARANGO_ORG_PREDICATE in call.args[0]
            assert ARANGO_OWN_APP in call.args[0]
            bind_vars = call.kwargs["bind_vars"]
            assert bind_vars["org_handle"] == f"organizations/{ORG}" and bind_vars["org_id"] == ORG
            assert bind_vars["@org_edge_collection"] == "orgAppRelation"

    @pytest.mark.asyncio
    async def test_user_connector_instances_require_the_callers_org_edge(
        self, arango_provider: ArangoHTTPProvider
    ) -> None:
        arango_provider.execute_query = AsyncMock(return_value=[])

        await arango_provider.get_user_connector_instances(
            collection="apps", user_id="user-1", org_id=ORG,
            team_scope="team", personal_scope="personal",
        )

        call = arango_provider.execute_query.await_args
        assert ARANGO_ORG_PREDICATE in call.args[0]
        assert ARANGO_OWN_APP in call.args[0]
        assert call.kwargs["bind_vars"]["org_handle"] == f"organizations/{ORG}"
        assert call.kwargs["bind_vars"]["@org_edge_collection"] == "orgAppRelation"


class TestAReadThatStartsFromTheLinkAsksForAnAppOfThatOrg:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("read", ["org-apps", "org-apps-by-id", "name-exists", "name-uniqueness"])
    async def test_neo4j(self, neo4j_provider: Neo4jProvider, read: str) -> None:
        run = neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await _read(neo4j_provider, read)
        alias = "app" if read.startswith("org-apps") else "doc"
        assert cypher_app_in_org(alias, "$org_id") in run.await_args.args[0]
        assert run.await_args.kwargs["parameters"]["org_id"] == ORG

    @pytest.mark.asyncio
    @pytest.mark.parametrize("read", ["org-apps", "org-apps-by-id", "name-exists", "name-uniqueness"])
    async def test_arango(self, arango_provider: ArangoHTTPProvider, read: str) -> None:
        run = arango_provider.execute_query = arango_provider.http_client.execute_aql = AsyncMock(return_value=[])
        await _read(arango_provider, read)
        query, bound = run.await_args.args[0], run.await_args.kwargs["bind_vars"]
        if read.startswith("org-apps"):
            assert aql_app_in_org("app", "@org_id") in query and bound["org_id"] == ORG
        else:       # the org is bound as its handle: the condition reads the id from the link
            assert aql_app_in_org("doc", "PARSE_IDENTIFIER(edge._from).key") in query
            assert "FILTER edge._from == @org_id" in query and bound["org_id"] == f"organizations/{ORG}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("write", [False, True], ids=["read", "write"])
    async def test_the_sync_state_of_neo4j(self, neo4j_provider: Neo4jProvider, *, write: bool) -> None:
        run = neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await _sync_state(neo4j_provider, write=write)
        assert cypher_app_in_org("app", "$org_id") in run.await_args.args[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("write", [False, True], ids=["read", "write"])
    async def test_the_sync_state_of_arango(self, arango_provider: ArangoHTTPProvider, *, write: bool) -> None:
        run = arango_provider.execute_query = arango_provider.http_client.execute_aql = AsyncMock(return_value=[])
        arango_provider.get_entity_id_by_email = AsyncMock(return_value="user-key-1")
        await _sync_state(arango_provider, write=write)
        assert any(aql_app_in_org("app", "@org_id") in call.args[0] for call in run.await_args_list)

    @pytest.mark.asyncio
    async def test_the_agent_reads_of_arango(self, arango_provider: ArangoHTTPProvider) -> None:
        run = arango_provider.execute_query = arango_provider.http_client.execute_aql = AsyncMock(return_value=[])
        await arango_provider.get_agent("agent-1", ORG)
        await arango_provider.get_all_agents("user-1", ORG)
        reads = [c for c in run.await_args_list if "agentHasKnowledge" in c.args[0]]
        assert len(reads) == 2
        for call, app in zip(reads, ("app_doc", "app_doc2"), strict=True):
            assert f'AND {aql_app_in_org(app, "@org_id")} AND LENGTH(' in call.args[0]
            assert call.kwargs["bind_vars"]["org_id"] == ORG


async def _sync_state(provider: Neo4jProvider | ArangoHTTPProvider, *, write: bool) -> None:
    if write:
        assert await provider.update_user_sync_state("a@example.com", "PAUSED", "Drive", org_id=ORG) is None
    else:
        assert await provider.get_user_sync_state("a@example.com", "Drive", org_id=ORG) is None


async def _read(provider: Neo4jProvider | ArangoHTTPProvider, read: str) -> None:
    if read == "name-exists":
        assert await provider.check_connector_name_exists("apps", "Drive", "team", ORG, "user-1") is False
    elif read == "name-uniqueness":
        assert await provider.check_connector_name_uniqueness("Drive", "team", ORG, "user-1", "apps", "orgAppRelation") is True
    else:
        assert await provider.get_org_apps(ORG, active_only=False, app_ids=["app-1"] if read == "org-apps-by-id" else None) == []


def _weighs_the_limit(kwargs: dict, limited: bool) -> bool:
    """A member's list with no scope weighs the limit whether the caller asks or not."""
    return limited or not kwargs


class TestTheAccessLimitIsAskedOnlyWhenTheCallerSaysSo:
    """A member's connectors page asks the lists with ``apply_access_limit`` (the limit filter in count and page alike); an
    admin's, and every other caller of a list with a scope, without it, so they read as before. The filter's answers are checked on
    real databases (``tests/permissions/test_access_limit_reach.py``)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kwargs", LISTING_CALLS)
    @pytest.mark.parametrize("limited", [True, False])
    async def test_neo4j_filtered_list(self, neo4j_provider: Neo4jProvider, kwargs: dict, limited: bool) -> None:
        await neo4j_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation", org_id=ORG, user_id="user-1", apply_access_limit=limited, **kwargs,
        )
        for call in neo4j_provider.client.execute_query.await_args_list:
            assert (_cypher_access_limit_keeps("doc") in call.args[0]) is _weighs_the_limit(kwargs, limited)
            assert call.kwargs["parameters"]["user_id"] == "user-1" and call.kwargs["parameters"]["org_id"] == ORG

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limited", [True, False])
    async def test_neo4j_user_instances(self, neo4j_provider: Neo4jProvider, limited: bool) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.get_user_connector_instances(
            collection="apps", user_id="user-1", org_id=ORG, team_scope="team", personal_scope="personal", apply_access_limit=limited,
        )
        assert (_cypher_access_limit_keeps("n") in neo4j_provider.client.execute_query.await_args.args[0]) is limited

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kwargs", LISTING_CALLS)
    @pytest.mark.parametrize("limited", [True, False])
    async def test_arango_filtered_list(self, arango_provider: ArangoHTTPProvider, kwargs: dict, limited: bool) -> None:
        await arango_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation", org_id=ORG, user_id="user-1", apply_access_limit=limited, **kwargs,
        )
        for call in arango_provider.execute_query.await_args_list:
            query = call.args[0]
            weighed = query.startswith(_aql_access_limit_user()) and _aql_access_limit_filter() in query
            assert weighed is _weighs_the_limit(kwargs, limited)
            assert call.kwargs["bind_vars"]["org_id"] == ORG and call.kwargs["bind_vars"]["user_id"] == "user-1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limited", [True, False])
    async def test_arango_user_instances(self, arango_provider: ArangoHTTPProvider, limited: bool) -> None:
        arango_provider.execute_query = AsyncMock(return_value=[])
        await arango_provider.get_user_connector_instances(
            collection="apps", user_id="user-1", org_id=ORG, team_scope="team", personal_scope="personal", apply_access_limit=limited,
        )
        call = arango_provider.execute_query.await_args
        assert (_aql_access_limit_filter() in call.args[0]) is limited
        assert call.kwargs["bind_vars"]["org_id"] == ORG
