import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import Connectors, OriginTypes
from app.core.org_context import OrgContext, bind
from app.exceptions.graph_db_exceptions import GraphQueryError
from app.models.entities import FileRecord, RecordType
from app.services.graph_db.common.org_scope import cypher_agent_in_org
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.common.team_grant_role import cypher_team_grant_role
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_GRACE_MS,
    MoveDestinationMissing,
)
from app.services.graph_db.neo4j.neo4j_client import (
    DEFAULT_LIVENESS_CHECK_TIMEOUT,
    DEFAULT_MAX_CONNECTION_LIFETIME,
)
from app.services.graph_db.neo4j.neo4j_provider import (
    BLOCK_DELETE_BATCH_SIZE,
    Neo4jProvider,
    _cypher_access_limit_keeps,
)
from tests.support.log_capture import failure_line
from tests.support.neo4j_walk_fake import WalkClient


@pytest.fixture
def neo4j_provider() -> Neo4jProvider:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock()
    provider.get_authenticated_as = AsyncMock(return_value=[])
    provider._resolve_acting_user_key_for_node = AsyncMock(side_effect=lambda user_key, *_: user_key)
    provider._authenticated_as_apps = AsyncMock(return_value=[])
    return provider


class TestDeleteEdgesBySourceKeys:
    @pytest.mark.asyncio
    async def test_exclude_keeps_matching_edges_and_drops_unstamped_ones(self, neo4j_provider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 2}])

        await neo4j_provider.delete_edges_by_source_keys(
            ["blocks/b1"], "recordLinks", filters={"source": "code_graph"}, exclude={"buildId": "new"},
        )

        query = neo4j_provider.client.execute_query.call_args.args[0]
        assert "(rel.buildId IS NULL OR rel.buildId <> $exclude_buildId)" in query
        assert neo4j_provider.client.execute_query.call_args.kwargs["parameters"]["exclude_buildId"] == "new"


    @pytest.mark.asyncio
    async def test_the_cutoff_is_tested_after_the_relationships_write_lock_is_taken(self, neo4j_provider) -> None:
        """A MATCH that saw an old generation must not delete the edge a newer build committed meanwhile: the cutoff and the exclusion are
        read once the lock is held, and the filters (which never change) stay in the MATCH."""
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 0}])

        await neo4j_provider.delete_edges_by_source_keys(
            ["blocks/b1"], "recordLinks", filters={"source": "code_graph"}, exclude={"buildId": "new"}, older_than={"buildGeneration": 7},
        )

        query = neo4j_provider.client.execute_query.call_args.args[0]
        lock = query.index("SET rel.matchLock = true")
        assert query.index("rel.source") < lock < query.index("rel.buildGeneration < $older_buildGeneration") < query.index("DELETE rel")
        assert lock < query.index("rel.buildId <> $exclude_buildId")
        assert query.index("REMOVE rel.matchLock") < query.index("WITH rel")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad", [{"exclude": {"a} DETACH DELETE n //": 1}}, {"older_than": {"gen eration": 1}}])
    async def test_a_property_name_that_is_not_a_plain_name_is_refused_before_any_text_is_built(self, neo4j_provider, bad) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 0}])

        with pytest.raises(ValueError, match="not a property name"):
            await neo4j_provider.delete_edges_by_source_keys(["blocks/b1"], "recordLinks", **bad)

        neo4j_provider.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_delete_with_no_cutoff_takes_no_lock(self, neo4j_provider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 0}])
        await neo4j_provider.delete_edges_by_source_keys(["blocks/b1"], "recordLinks", filters={"source": "code_graph"})
        assert "matchLock" not in neo4j_provider.client.execute_query.call_args.args[0]


class TestDeleteBlocksForRecords:
    @pytest.mark.asyncio
    async def test_empty_record_ids_is_a_noop(self, neo4j_provider) -> None:
        assert await neo4j_provider.delete_blocks_for_records([]) == 0
        neo4j_provider.client.execute_query.assert_not_called()

    @pytest.mark.asyncio
    async def test_detaches_blocks_by_record_id(self, neo4j_provider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 3}])

        removed = await neo4j_provider.delete_blocks_for_records(["r1"], transaction="txn1")

        assert removed == 3
        query = neo4j_provider.client.execute_query.call_args.args[0]
        # DETACH so the cross-file CALLS/IMPORTS edges other files point in with
        # go too -- those name a block, never its record.
        assert "DETACH DELETE n" in query
        assert "n.recordId IN $record_ids" in query
        assert "LIMIT $limit" in query
        assert neo4j_provider.client.execute_query.call_args.kwargs["parameters"] == {
            "record_ids": ["r1"],
            "limit": BLOCK_DELETE_BATCH_SIZE,
        }

    @pytest.mark.asyncio
    async def test_pages_until_a_short_batch(self, neo4j_provider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"deleted": BLOCK_DELETE_BATCH_SIZE}],
                [{"deleted": BLOCK_DELETE_BATCH_SIZE}],
                [{"deleted": 12}],
            ]
        )

        removed = await neo4j_provider.delete_blocks_by_connector_id("c1", transaction="txn1")

        assert removed == BLOCK_DELETE_BATCH_SIZE * 2 + 12
        assert neo4j_provider.client.execute_query.await_count == 3
        assert "n.connectorId = $connector_id" in (
            neo4j_provider.client.execute_query.call_args_list[0].args[0]
        )


class TestConnectionManagement:
    @pytest.mark.asyncio
    async def test_connect_success_uses_env_values(self):
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())

        with patch.dict(
            "os.environ",
            {
                "NEO4J_URI": "bolt://neo4j.test:7687",
                "NEO4J_USERNAME": "neo-user",
                "NEO4J_PASSWORD": "secret",
                "NEO4J_DATABASE": "graphdb",
            },
            clear=False,
        ), patch("app.services.graph_db.neo4j.neo4j_provider.Neo4jClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.connect = AsyncMock(return_value=True)
            mock_client_cls.return_value = mock_client

            result = await provider.connect()

        assert result is True
        mock_client_cls.assert_called_once()
        _, kwargs = mock_client_cls.call_args
        assert kwargs["uri"] == "bolt://neo4j.test:7687"
        assert kwargs["username"] == "neo-user"
        assert kwargs["password"] == "secret"
        assert kwargs["database"] == "graphdb"
        assert provider.client is mock_client

    @pytest.mark.asyncio
    async def test_connect_uses_defaults_for_optional_env_vars(self):
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())

        with patch.dict("os.environ", {"NEO4J_PASSWORD": "secret"}, clear=True), patch(
            "app.services.graph_db.neo4j.neo4j_provider.Neo4jClient"
        ) as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.connect = AsyncMock(return_value=True)
            mock_client_cls.return_value = mock_client

            result = await provider.connect()

        assert result is True
        _, kwargs = mock_client_cls.call_args
        assert kwargs["uri"] == "bolt://localhost:7687"
        assert kwargs["username"] == "neo4j"
        assert kwargs["database"] == "neo4j"
        assert kwargs["max_connection_lifetime"] == DEFAULT_MAX_CONNECTION_LIFETIME
        assert kwargs["liveness_check_timeout"] == DEFAULT_LIVENESS_CHECK_TIMEOUT

    @staticmethod
    async def _client_kwargs(env: dict[str, str]) -> dict:
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        with patch.dict("os.environ", {"NEO4J_PASSWORD": "secret", **env}, clear=True), patch(
            "app.services.graph_db.neo4j.neo4j_provider.Neo4jClient"
        ) as mock_client_cls:
            mock_client_cls.return_value.connect = AsyncMock(return_value=True)
            assert await provider.connect() is True
        return mock_client_cls.call_args.kwargs

    @pytest.mark.asyncio
    async def test_connection_lifetime_and_liveness_come_from_env(self) -> None:
        kwargs = await self._client_kwargs(
            {"NEO4J_MAX_CONNECTION_LIFETIME": "240", "NEO4J_LIVENESS_CHECK_TIMEOUT": "0"}
        )

        assert kwargs["max_connection_lifetime"] == 240.0
        assert kwargs["liveness_check_timeout"] == 0.0

    # Compose passes an unset knob through as "": that must mean the default.
    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", ["", "  ", "abc", "-5", "nan", "inf"])
    async def test_unusable_connection_timeouts_fall_back_to_defaults(self, raw: str) -> None:
        kwargs = await self._client_kwargs(
            {"NEO4J_MAX_CONNECTION_LIFETIME": raw, "NEO4J_LIVENESS_CHECK_TIMEOUT": raw}
        )

        assert kwargs["max_connection_lifetime"] == DEFAULT_MAX_CONNECTION_LIFETIME
        assert kwargs["liveness_check_timeout"] == DEFAULT_LIVENESS_CHECK_TIMEOUT

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("env", "expected"), [({}, 120.0), ({"NEO4J_TRANSACTION_TIMEOUT": "600"}, 600.0), ({"NEO4J_TRANSACTION_TIMEOUT": "bad"}, 120.0)])
    async def test_connect_reads_the_transaction_timeout_from_the_environment(self, env, expected) -> None:
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())

        with patch.dict("os.environ", {"NEO4J_PASSWORD": "secret", **env}, clear=True), patch(
            "app.services.graph_db.neo4j.neo4j_provider.Neo4jClient"
        ) as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.connect = AsyncMock(return_value=True)
            mock_client_cls.return_value = mock_client
            await provider.connect()

        assert mock_client_cls.call_args.kwargs["transaction_timeout"] == expected

    @pytest.mark.asyncio
    async def test_connect_returns_false_when_password_missing(self):
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())

        with patch.dict("os.environ", {}, clear=True):
            result = await provider.connect()

        assert result is False
        assert provider.client is None

    @pytest.mark.asyncio
    async def test_connect_returns_false_when_client_connect_returns_false(self):
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())

        with patch.dict("os.environ", {"NEO4J_PASSWORD": "secret"}, clear=True), patch(
            "app.services.graph_db.neo4j.neo4j_provider.Neo4jClient"
        ) as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.connect = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client

            result = await provider.connect()

        assert result is False
        assert provider.client is None

    @pytest.mark.asyncio
    async def test_connect_returns_false_when_client_ctor_raises(self):
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())

        with patch.dict("os.environ", {"NEO4J_PASSWORD": "secret"}, clear=True), patch(
            "app.services.graph_db.neo4j.neo4j_provider.Neo4jClient",
            side_effect=RuntimeError("bad config"),
        ):
            result = await provider.connect()

        assert result is False
        assert provider.client is None

    @pytest.mark.asyncio
    async def test_disconnect_calls_client_and_returns_true(self):
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        mock_client = AsyncMock()
        mock_client.disconnect = AsyncMock(return_value=True)
        provider.client = mock_client

        result = await provider.disconnect()

        assert result is True
        mock_client.disconnect.assert_awaited_once()
        assert provider.client is None

    @pytest.mark.asyncio
    async def test_disconnect_without_client_returns_true(self):
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        provider.client = None

        result = await provider.disconnect()

        assert result is True
        assert provider.client is None

    @pytest.mark.asyncio
    async def test_disconnect_returns_false_when_client_disconnect_raises(self):
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        mock_client = AsyncMock()
        mock_client.disconnect = AsyncMock(side_effect=RuntimeError("disconnect failed"))
        provider.client = mock_client

        result = await provider.disconnect()

        assert result is False
        assert provider.client is mock_client


class TestPrivateHelperDelegation:
    def test_get_label_delegates_to_collection_to_label(self):
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.collection_to_label",
            return_value="AgentInstances",
        ) as mock_mapper:
            result = provider._get_label("agentInstances")
        assert result == "AgentInstances"
        mock_mapper.assert_called_once_with("agentInstances")

    def test_get_relationship_type_delegates_to_edge_mapper(self):
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.edge_collection_to_relationship",
            return_value="AGENT_HAS_TOOLSET",
        ) as mock_mapper:
            result = provider._get_relationship_type("agentHasToolset")
        assert result == "AGENT_HAS_TOOLSET"
        mock_mapper.assert_called_once_with("agentHasToolset")

    @pytest.mark.asyncio
    async def test_initialize_schema_delegates_to_ensure_schema(self):
        provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        provider.ensure_schema = AsyncMock(return_value=None)  # type: ignore[method-assign]

        await provider._initialize_schema()

        provider.ensure_schema.assert_awaited_once()


class TestListingStateStaysInternal:
    def test_a_document_handed_out_carries_no_listing_property(self, neo4j_provider: Neo4jProvider):
        node = {"id": "r1", "recordName": "Plan", "khSortName": "plan", "khScope": "s1"}

        assert neo4j_provider._neo4j_to_arango_node(node, "records") == {
            "id": "r1", "_key": "r1", "_id": "records/r1", "recordName": "Plan",
        }
        assert node["khSortName"] == "plan"

    def test_in_place_converts_the_given_dict(self, neo4j_provider: Neo4jProvider) -> None:
        node = {"id": "r1", "recordName": "Plan", "khSortName": "plan", "khScope": "s1"}

        out = neo4j_provider._neo4j_to_arango_node(node, "records", in_place=True)

        assert out is node
        assert out == {"id": "r1", "_key": "r1", "_id": "records/r1", "recordName": "Plan"}


class TestCheckToolsetInstanceInUse:
    @pytest.mark.asyncio
    async def test_returns_empty_when_query_returns_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=None)

        result = await neo4j_provider.check_toolset_instance_in_use("inst-1")

        assert result == []

    @pytest.mark.asyncio
    async def test_dedupes_by_id_not_name(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {"agentId": "neo4j-id-1", "agentName": "kb-agent"},
                {"agentId": "neo4j-id-2", "agentName": "kb-agent"},
                {"agentId": "neo4j-id-1", "agentName": "kb-agent"},
            ]
        )

        result = await neo4j_provider.check_toolset_instance_in_use("inst-1")

        assert result == ["kb-agent", "kb-agent"]
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_passes_parameters_and_txn_id(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider.check_toolset_instance_in_use("inst-123", transaction="txn-1")

        neo4j_provider.client.execute_query.assert_awaited_once()
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"instance_id": "inst-123"}
        assert kwargs["txn_id"] == "txn-1"

    @pytest.mark.asyncio
    async def test_raises_on_query_error(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("neo4j down"))

        with pytest.raises(RuntimeError, match="neo4j down"):
            await neo4j_provider.check_toolset_instance_in_use("inst-1")


class TestCheckMcpInstanceInUse:
    @pytest.mark.asyncio
    async def test_returns_agent_names_deduped_by_id(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {"agentId": "a1", "agentName": "Sales bot"},
                {"agentId": "a2", "agentName": "Sales bot"},
                {"agentId": "a1", "agentName": "Sales bot"},
            ]
        )

        assert await neo4j_provider.check_mcp_instance_in_use("inst-1") == ["Sales bot", "Sales bot"]

    @pytest.mark.asyncio
    async def test_queries_mcp_server_nodes_and_skips_deleted_agents(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider.check_mcp_instance_in_use("inst-9", transaction="txn-1")

        query = neo4j_provider.client.execute_query.await_args.args[0]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert "AgentMcpServer" in query
        assert "AGENT_HAS_MCP_SERVER" in query
        assert "isDeleted" in query
        assert kwargs["parameters"] == {"instance_id": "inst-9"}
        assert kwargs["txn_id"] == "txn-1"

    @pytest.mark.asyncio
    async def test_raises_on_query_error(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("neo4j down"))

        with pytest.raises(RuntimeError, match="neo4j down"):
            await neo4j_provider.check_mcp_instance_in_use("inst-1")


class TestGetAgentsUsingMcpInstance:
    @pytest.mark.asyncio
    async def test_lists_each_agent_once_with_its_id_and_name(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {"agentId": "a1", "agentName": "Sales bot"},
                {"agentId": "a2", "agentName": "Sales bot"},
                {"agentId": "a1", "agentName": "Sales bot"},
            ]
        )

        assert await neo4j_provider.get_agents_using_mcp_instance("inst-1", "org-1") == [
            {"id": "a1", "name": "Sales bot"},
            {"id": "a2", "name": "Sales bot"},
        ]

    @pytest.mark.asyncio
    async def test_the_query_keeps_only_live_agents_whose_creator_is_in_the_org(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider.get_agents_using_mcp_instance("inst-9", "org-1", transaction="txn-1")

        query = neo4j_provider.client.execute_query.await_args.args[0]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert "AGENT_HAS_MCP_SERVER" in query and "isDeleted" in query
        assert "{id: agent.createdBy}" in query and "creator.orgId = $org_id" in query
        assert kwargs["parameters"] == {"instance_id": "inst-9", "org_id": "org-1"}
        assert kwargs["txn_id"] == "txn-1"

    @pytest.mark.asyncio
    async def test_an_org_is_required(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        with pytest.raises(ValueError):
            await neo4j_provider.get_agents_using_mcp_instance("inst-1", "")
        neo4j_provider.client.execute_query.assert_not_awaited()


class TestCheckApiToolsetInUse:
    @pytest.mark.asyncio
    async def test_returns_agent_names_deduped_by_id(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"agentId": "a1", "agentName": "Support bot"}, {"agentId": "a1", "agentName": "Support bot"}]
        )
        assert await neo4j_provider.check_api_toolset_in_use("t1") == ["Support bot"]

    @pytest.mark.asyncio
    async def test_matches_the_toolsets_entries_and_skips_deleted_agents(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider.check_api_toolset_in_use("t9", transaction="txn-1")

        query = neo4j_provider.client.execute_query.await_args.args[0]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert "apiToolsetTools" in query and "STARTS WITH $prefix" in query and "isDeleted" in query
        # The trailing ":" keeps toolset "t9" from matching "t90".
        assert kwargs["parameters"] == {"prefix": "t9:"}
        assert kwargs["txn_id"] == "txn-1"


class TestCheckConnectorInUse:
    @pytest.fixture(autouse=True)
    def _in_one_organization(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.services.graph_db.neo4j.neo4j_provider.current_org_id", lambda: "org-1")

    @pytest.mark.asyncio
    async def test_returns_empty_when_no_agents(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.check_connector_in_use("conn-1")

        assert result == []

    @pytest.mark.asyncio
    async def test_dedupes_by_id_not_name(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {"agentId": "neo4j-id-1", "agentName": "kb-agent"},
                {"agentId": "neo4j-id-2", "agentName": "kb-agent"},
                {"agentId": "neo4j-id-1", "agentName": "kb-agent"},
            ]
        )

        result = await neo4j_provider.check_connector_in_use("conn-1")

        assert [(a["id"], a["name"]) for a in result] == [("neo4j-id-1", "kb-agent"), ("neo4j-id-2", "kb-agent")]

    @pytest.mark.asyncio
    async def test_handles_none_result_as_empty_list(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=None)

        result = await neo4j_provider.check_connector_in_use("conn-1")

        assert result == []

    @pytest.mark.asyncio
    async def test_passes_parameters_and_txn_id(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider.check_connector_in_use("conn-123", transaction="txn-2")

        neo4j_provider.client.execute_query.assert_awaited_once()
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"connector_id": "conn-123", "org_id": "org-1"}
        assert cypher_agent_in_org("agent", "$org_id") in neo4j_provider.client.execute_query.await_args.args[0]
        assert kwargs["txn_id"] == "txn-2"

    @pytest.mark.asyncio
    async def test_raises_on_query_error(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("neo4j down"))

        with pytest.raises(RuntimeError, match="neo4j down"):
            await neo4j_provider.check_connector_in_use("conn-1")


class TestGetAgentsByModelKey:
    @pytest.mark.asyncio
    async def test_returns_empty_when_no_rows(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.get_agents_by_model_key("org-1", "model-key-1")

        assert result == []


class TestGetAgent:
    @pytest.mark.asyncio
    async def test_returns_none_when_agent_not_found(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.get_agent("agent-1")

        assert result is None

    @pytest.mark.asyncio
    async def test_returns_agent_with_toolsets_knowledge_and_share_flag(
        self, neo4j_provider: Neo4jProvider
    ):
        # New batched projection order: agent → toolsets → knowledge → batched
        # app/KB doc lookup (via client.execute_query) → skills → org-share.
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"agent": {"id": "agent-1", "name": "Agent One"}}],  # agent query
                [{"agent_id": "agent-1", "toolset": {"_key": "ts1", "name": "Toolset1", "tools": []}}],  # toolsets
                [{"agent_id": "agent-1", "_key": "k1", "connectorId": "conn-1", "filters": "{}"}],  # knowledge
                [{"app": {"id": "conn-1", "name": "Jira", "type": "APP"}}],  # the org's apps, by id
                [{"name": "pdf-extractor", "description": "Extracts tables", "category": "docs",
                  "subcategory": None, "version": "1.0.0", "status": "active",
                  "deprecatedReason": None, "replacedBy": None}],  # skills
                [],  # mcp servers projection
                [{"share_with_org": True}],  # org share query
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda node, _collection, **_: {**node, "_key": node.get("id")}
        )

        result = await neo4j_provider.get_agent("agent-1", org_id="org-1", transaction="txn-1")

        assert result is not None
        assert result["_key"] == "agent-1"
        assert result["toolsets"] == [{"_key": "ts1", "name": "Toolset1", "tools": []}]
        assert result["knowledge"][0]["name"] == "Jira"
        assert result["knowledge"][0]["type"] == "APP"
        assert result["skills"] == [{
            "name": "pdf-extractor", "description": "Extracts tables", "category": "docs",
            "subcategory": None, "version": "1.0.0", "status": "active",
            "deprecatedReason": None, "replacedBy": None,
        }]
        assert result["shareWithOrg"] is True

    @pytest.mark.asyncio
    async def test_a_failed_mcp_read_is_flagged_on_the_agent(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"agent": {"id": "agent-1", "name": "Agent One"}}],  # agent query
                [],  # toolsets query
                [],  # knowledge query
                [],  # skills query
                [],  # org share query
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            return_value={"_key": "agent-1", "name": "Agent One"}
        )
        neo4j_provider._project_agents_mcp_servers = AsyncMock(side_effect=RuntimeError("read timed out"))  # type: ignore[method-assign]

        result = await neo4j_provider.get_agent("agent-1")

        assert result is not None
        assert result["mcpServers"] == []
        assert result["mcpServersUnavailable"] is True

    @pytest.mark.asyncio
    async def test_returns_empty_toolsets_and_knowledge_when_no_rows(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"agent": {"id": "agent-1", "name": "Agent One"}}],  # agent query
                [],  # toolsets query
                [],  # knowledge query
                [],  # skills query
                [],  # mcp servers projection
                [],  # org share query
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            return_value={"_key": "agent-1", "name": "Agent One"}
        )

        result = await neo4j_provider.get_agent("agent-1")

        assert result is not None
        assert result["toolsets"] == []
        assert result["knowledge"] == []
        assert result["skills"] == []
        assert result["mcpServers"] == []
        assert result["shareWithOrg"] is False

    @pytest.mark.asyncio
    async def test_invalid_filters_json_falls_back_to_empty_dict(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"agent": {"id": "agent-1", "name": "Agent One"}}],  # agent query
                [],  # toolsets query
                [{"agent_id": "agent-1", "_key": "k1", "connectorId": "conn-1", "filters": "{not-json"}],  # knowledge
                [{"app": {"id": "conn-1", "name": "Connector One", "type": "APP"}}],  # the org's apps, by id
                [],  # skills query
                [],  # mcp servers projection
                [],  # org share query
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda node, _collection, **_: {**node, "_key": node.get("id")}
        )

        result = await neo4j_provider.get_agent("agent-1", org_id="org-1")

        assert result is not None
        assert result["knowledge"][0]["filtersParsed"] == {}

    @pytest.mark.asyncio
    async def test_returns_none_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("boom"))

        result = await neo4j_provider.get_agent("agent-1")

        assert result is None


class TestProjectAgentSkills:
    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_skills_assigned(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider._project_agent_skills("agent-1")

        assert result == []

    @pytest.mark.asyncio
    async def test_maps_rows_to_skill_dicts(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {
                    "name": "pdf-extractor", "description": "Extracts tables",
                    "category": "docs", "subcategory": "tables",
                    "version": "1.2.0", "status": "active",
                },
                {
                    "name": "csv-cleaner", "description": "Cleans CSV data",
                    "category": "docs", "subcategory": None,
                    "version": "2.0.0", "status": "deprecated",
                    "deprecatedReason": "superseded", "replacedBy": "csv-cleaner-v2",
                },
            ]
        )

        result = await neo4j_provider._project_agent_skills("agent-1", transaction="txn-1")

        assert result == [
            {
                "name": "pdf-extractor", "description": "Extracts tables",
                "category": "docs", "subcategory": "tables",
                "version": "1.2.0", "status": "active",
                "deprecatedReason": None, "replacedBy": None,
            },
            {
                "name": "csv-cleaner", "description": "Cleans CSV data",
                "category": "docs", "subcategory": None,
                "version": "2.0.0", "status": "deprecated",
                "deprecatedReason": "superseded", "replacedBy": "csv-cleaner-v2",
            },
        ]
        call_args = neo4j_provider.client.execute_query.await_args
        query = call_args.args[0]
        assert "skill.deprecatedReason AS deprecatedReason" in query
        assert "skill.replacedBy AS replacedBy" in query
        assert call_args.kwargs["parameters"] == {"agent_id": "agent-1"}
        assert call_args.kwargs["txn_id"] == "txn-1"


class TestCheckAgentPermission:
    @pytest.mark.asyncio
    async def test_returns_individual_access(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"role": "OWNER", "access_type": "INDIVIDUAL"}]
        )

        result = await neo4j_provider.check_agent_permission("agent-1", "user-1", "org-1")

        assert result is not None
        assert result["access_type"] == "INDIVIDUAL"
        assert result["user_role"] == "OWNER"
        assert result["can_edit"] is True
        assert result["can_delete"] is True
        assert result["can_share"] is True
        assert result["can_view"] is True

    @pytest.mark.asyncio
    async def test_returns_org_access_when_individual_missing(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [],  # individual query — no individual access
                [{"role": "WRITER", "access_type": "ORG"}],  # org query
            ]
        )

        result = await neo4j_provider.check_agent_permission("agent-1", "user-1", "org-1")

        assert result is not None
        assert result["access_type"] == "ORG"
        assert result["user_role"] == "WRITER"
        assert result["can_edit"] is True
        assert result["can_delete"] is False
        assert result["can_share"] is False

    @pytest.mark.asyncio
    async def test_returns_none_when_no_access(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [],  # individual query
                [],  # org query
            ]
        )

        result = await neo4j_provider.check_agent_permission("agent-1", "user-1", "org-1")

        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("db down"))

        result = await neo4j_provider.check_agent_permission("agent-1", "user-1", "org-1")

        assert result is None


class TestGetAgentsByWebSearchProvider:
    @pytest.mark.asyncio
    async def test_returns_empty_when_no_rows(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.get_agents_by_web_search_provider("org-1", "serper")

        assert result == []


class TestGetAllAgents:
    @pytest.mark.asyncio
    async def test_returns_list_when_paging_not_requested(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [
                    {
                        "agent": {"id": "a1", "name": "Agent 1", "updatedAtTimestamp": 10},
                        "role": "OWNER",
                        "access_type": "INDIVIDUAL",
                        "priority": 1,
                    }
                ],
                [{"org_shared_ids": ["a1"]}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda data, _collection: {"_key": data["id"], "name": data["name"], "updatedAtTimestamp": data.get("updatedAtTimestamp")}
        )
        neo4j_provider._project_agents_toolsets_and_knowledge = AsyncMock(return_value={"a1": {"toolsets": [], "knowledge": []}})  # type: ignore[method-assign]
        neo4j_provider._project_agents_mcp_servers = AsyncMock(return_value={})  # type: ignore[method-assign]

        result = await neo4j_provider.get_all_agents("user-1", "org-1")

        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0]["_key"] == "a1"
        assert result[0]["shareWithOrg"] is True
        assert result[0]["can_delete"] is True

    @pytest.mark.asyncio
    async def test_a_failed_mcp_read_is_flagged_not_passed_off_as_no_servers(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"agent": {"id": "a1", "name": "Agent 1", "updatedAtTimestamp": 10}, "role": "OWNER",
                  "access_type": "INDIVIDUAL", "priority": 1}],
                [{"org_shared_ids": []}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda data, _collection: {"_key": data["id"], "name": data["name"], "updatedAtTimestamp": data.get("updatedAtTimestamp")}
        )
        neo4j_provider._project_agents_toolsets_and_knowledge = AsyncMock(return_value={"a1": {"toolsets": [], "knowledge": []}})  # type: ignore[method-assign]
        neo4j_provider._project_agents_mcp_servers = AsyncMock(side_effect=RuntimeError("read timed out"))  # type: ignore[method-assign]

        (agent,) = await neo4j_provider.get_all_agents("user-1", "org-1")

        assert agent["mcpServers"] == []
        assert agent["mcpServersUnavailable"] is True

    @pytest.mark.asyncio
    async def test_a_successful_mcp_read_carries_no_flag(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"agent": {"id": "a1", "name": "Agent 1", "updatedAtTimestamp": 10}, "role": "OWNER",
                  "access_type": "INDIVIDUAL", "priority": 1}],
                [{"org_shared_ids": []}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda data, _collection: {"_key": data["id"], "name": data["name"], "updatedAtTimestamp": data.get("updatedAtTimestamp")}
        )
        neo4j_provider._project_agents_toolsets_and_knowledge = AsyncMock(return_value={"a1": {"toolsets": [], "knowledge": []}})  # type: ignore[method-assign]
        neo4j_provider._project_agents_mcp_servers = AsyncMock(return_value={"a1": [{"instanceId": "i1"}]})  # type: ignore[method-assign]

        (agent,) = await neo4j_provider.get_all_agents("user-1", "org-1")

        assert agent["mcpServers"] == [{"instanceId": "i1"}]
        assert "mcpServersUnavailable" not in agent

    @pytest.mark.asyncio
    async def test_dedupes_and_keeps_highest_priority_permission(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [
                    {
                        "agent": {"id": "a1", "name": "Agent 1", "updatedAtTimestamp": 10},
                        "role": "READER",
                        "access_type": "ORG",
                        "priority": 3,
                    },
                    {
                        "agent": {"id": "a1", "name": "Agent 1", "updatedAtTimestamp": 10},
                        "role": "OWNER",
                        "access_type": "INDIVIDUAL",
                        "priority": 1,
                    },
                ],
                [{"org_shared_ids": []}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda data, _collection: {"_key": data["id"], "name": data["name"], "updatedAtTimestamp": data.get("updatedAtTimestamp")}
        )
        neo4j_provider._project_agents_toolsets_and_knowledge = AsyncMock(return_value={"a1": {"toolsets": [], "knowledge": []}})  # type: ignore[method-assign]
        neo4j_provider._project_agents_mcp_servers = AsyncMock(return_value={})  # type: ignore[method-assign]

        result = await neo4j_provider.get_all_agents("user-1", "org-1")

        assert isinstance(result, list)
        assert len(result) == 1
        assert result[0]["user_role"] == "OWNER"
        assert result[0]["access_type"] == "INDIVIDUAL"
        assert result[0]["can_delete"] is True

    @pytest.mark.asyncio
    async def test_returns_paginated_response_with_total_items(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [
                    {"agent": {"id": "a1", "name": "A", "updatedAtTimestamp": 30}, "role": "OWNER", "access_type": "INDIVIDUAL", "priority": 1},
                    {"agent": {"id": "a2", "name": "B", "updatedAtTimestamp": 20}, "role": "OWNER", "access_type": "INDIVIDUAL", "priority": 1},
                    {"agent": {"id": "a3", "name": "C", "updatedAtTimestamp": 10}, "role": "OWNER", "access_type": "INDIVIDUAL", "priority": 1},
                ],
                [{"org_shared_ids": []}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda data, _collection: {"_key": data["id"], "name": data["name"], "updatedAtTimestamp": data.get("updatedAtTimestamp")}
        )
        neo4j_provider._project_agents_toolsets_and_knowledge = AsyncMock(return_value={"a2": {"toolsets": [], "knowledge": []}})  # type: ignore[method-assign]
        neo4j_provider._project_agents_mcp_servers = AsyncMock(return_value={})  # type: ignore[method-assign]

        result = await neo4j_provider.get_all_agents("user-1", "org-1", page=2, limit=1)

        assert isinstance(result, dict)
        assert result["totalItems"] == 3
        assert len(result["agents"]) == 1
        assert result["agents"][0]["_key"] == "a2"

    @pytest.mark.asyncio
    async def test_search_is_normalized_and_passed_to_query(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.get_all_agents("user-1", "org-1", search="  AGENT  ")

        assert result == []
        call_kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert call_kwargs["parameters"]["q"] == "agent"

    @pytest.mark.asyncio
    async def test_org_share_defaults_false_when_no_agents(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.get_all_agents("user-1", "org-1")

        assert result == []


class TestUpdateAgent:
    @pytest.mark.asyncio
    async def test_returns_false_when_no_permission(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.check_agent_permission = AsyncMock(return_value=None)  # type: ignore[method-assign]

        result = await neo4j_provider.update_agent("a1", {"name": "New"}, "u1", "o1")

        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_when_user_cannot_edit(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.check_agent_permission = AsyncMock(  # type: ignore[method-assign]
            return_value={"can_edit": False}
        )

        result = await neo4j_provider.update_agent("a1", {"name": "New"}, "u1", "o1")

        assert result is False

    @pytest.mark.asyncio
    async def test_updates_allowed_fields_and_models_and_returns_true(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.check_agent_permission = AsyncMock(  # type: ignore[method-assign]
            return_value={"can_edit": True}
        )
        neo4j_provider.update_node = AsyncMock(return_value=True)  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.get_epoch_timestamp_in_ms",
            return_value=123456789,
        ):
            result = await neo4j_provider.update_agent(
                "a1",
                {
                    "name": "Updated Name",
                    "description": "Updated Description",
                    "unknownField": "ignore-me",
                    "models": [
                        {"modelKey": "mk1", "modelName": "gpt4"},
                        {"modelKey": "mk1", "modelName": "gpt4"},  # duplicate
                        "mk2_modelX",
                        "mk3",
                    ],
                },
                "u1",
                "o1",
                transaction="txn-1",
            )

        assert result is True
        neo4j_provider.update_node.assert_awaited_once()
        args, kwargs = neo4j_provider.update_node.await_args
        assert args[0] == "a1"
        # CollectionNames.AGENT_INSTANCES.value
        assert args[1] == "agentInstances"
        payload = args[2]
        assert payload["updatedAtTimestamp"] == 123456789
        assert payload["updatedBy"] == "u1"
        assert payload["name"] == "Updated Name"
        assert payload["description"] == "Updated Description"
        assert "unknownField" not in payload
        assert payload["models"] == ["mk1_gpt4", "mk2_modelX", "mk3"]
        assert kwargs["transaction"] == "txn-1"

    @pytest.mark.asyncio
    async def test_models_none_becomes_empty_list(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.check_agent_permission = AsyncMock(  # type: ignore[method-assign]
            return_value={"can_edit": True}
        )
        neo4j_provider.update_node = AsyncMock(return_value=True)  # type: ignore[method-assign]

        await neo4j_provider.update_agent("a1", {"models": None}, "u1", "o1")

        args, _kwargs = neo4j_provider.update_node.await_args
        payload = args[2]
        assert payload["models"] == []

    @pytest.mark.asyncio
    async def test_returns_false_when_update_node_fails(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.check_agent_permission = AsyncMock(  # type: ignore[method-assign]
            return_value={"can_edit": True}
        )
        neo4j_provider.update_node = AsyncMock(return_value=False)  # type: ignore[method-assign]

        result = await neo4j_provider.update_agent("a1", {"name": "N"}, "u1", "o1")

        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.check_agent_permission = AsyncMock(side_effect=RuntimeError("perm error"))  # type: ignore[method-assign]

        result = await neo4j_provider.update_agent("a1", {"name": "N"}, "u1", "o1")

        assert result is False


class TestDeleteAgent:
    @pytest.mark.asyncio
    async def test_returns_false_when_agent_not_found(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_document = AsyncMock(return_value=None)  # type: ignore[method-assign]

        result = await neo4j_provider.delete_agent("a1", "u1", "o1")

        assert result is False


class TestHardDeleteAgent:
    @pytest.mark.asyncio
    async def test_hard_delete_happy_path_returns_aggregate_counts(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"kid_list": ["k1", "k2"], "rel_count": 2}],  # step 1
                [{"deleted_count": 2}],  # step 2 knowledge delete
                # steps 3-7, one statement: 2 agent->toolset rels, 2 orphaned toolsets, 2 tools only they held, 3 toolset->tool rels
                [{"agent_rels": 2, "deleted_count": 2, "tool_count": 2, "rel_count": 3}],
                # step 7b, one statement: 1 agent->MCP server rel, 1 orphaned server, 1 tool only it held, its 2 server->tool rels
                [{"agent_rels": 1, "deleted_count": 1, "tool_count": 1, "rel_count": 2}],
                [{"deleted_count": 1}],  # step 8 delete agent
            ]
        )

        result = await neo4j_provider.hard_delete_agent("agent-1", transaction="txn-1")

        assert result == {
            "agents_deleted": 1,
            "toolsets_deleted": 2,
            "tools_deleted": 3,  # 2 toolset tools + 1 MCP tool
            "knowledge_deleted": 2,
            "edges_deleted": 10,  # 2 + 3 + 2 + 1 agent->server + 2 server->tool
            "mcp_servers_deleted": 1,
        }
        assert neo4j_provider.client.execute_query.await_count == 5
        # the agent's toolset and server links and the cleanup they lead to are one statement each: a failed cleanup keeps the
        # links for a retry
        steps_3_7 = neo4j_provider.client.execute_query.await_args_list[2].args[0]
        assert "DELETE x" in steps_3_7 and "DETACH DELETE tool" in steps_3_7 and "DETACH DELETE toolset" in steps_3_7
        step_7b = neo4j_provider.client.execute_query.await_args_list[3].args[0]
        assert "DELETE x" in step_7b and "DETACH DELETE tool" in step_7b and "DETACH DELETE server" in step_7b

    @pytest.mark.asyncio
    async def test_skips_knowledge_and_toolset_branches_when_lists_empty(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"kid_list": [], "rel_count": 0}],  # step 1
                [],  # steps 3-7: no toolset
                [],  # step 7b: no MCP server
                [{"deleted_count": 1}],  # step 8
            ]
        )

        result = await neo4j_provider.hard_delete_agent("agent-1")

        assert result == {
            "agents_deleted": 1,
            "toolsets_deleted": 0,
            "tools_deleted": 0,
            "knowledge_deleted": 0,
            "edges_deleted": 0,
            "mcp_servers_deleted": 0,
        }
        # Only steps 1, 3-7 (the toolset statement), 7b (the MCP server statement), 8 should execute in this branch
        assert neo4j_provider.client.execute_query.await_count == 4

    @pytest.mark.asyncio
    async def test_handles_none_results_without_crashing(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                None,  # step 1
                None,  # steps 3-7
                None,  # step 7b
                None,  # step 8
            ]
        )

        result = await neo4j_provider.hard_delete_agent("agent-1")

        assert result == {
            "agents_deleted": 0,
            "toolsets_deleted": 0,
            "tools_deleted": 0,
            "knowledge_deleted": 0,
            "edges_deleted": 0,
            "mcp_servers_deleted": 0,
        }


class TestHardDeleteAllAgents:
    @pytest.mark.asyncio
    async def test_hard_delete_all_happy_path_returns_aggregate_counts(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"knowledge_ids": ["k1", "k2"]}],  # step 1
                [{"rel_count": 3}],  # step 2
                [{"knowledge_count": 2}],  # step 3
                [{"toolset_ids": ["ts1"]}],  # step 4
                [{"tool_ids": ["t1", "t2"]}],  # step 5
                [{"rel_count": 2}],  # step 6
                [{"tool_count": 2}],  # step 7
                [{"rel_count": 1}],  # step 8
                [{"toolset_count": 1}],  # step 9
                # step 9b, one statement: 1 MCP tool with its link, 1 agent -> server link, 1 server with a link to a tool a
                # server outside the set holds
                [{"tool_count": 1, "server_count": 1, "rel_count": 3}],
                [{"perm_count": 4}],  # step 10
                [{"agent_count": 5}],  # step 11 count
                [],  # step 11 detach delete
            ]
        )

        result = await neo4j_provider.hard_delete_all_agents(transaction="txn-all")

        assert result == {
            "agents_deleted": 5,
            "toolsets_deleted": 1,
            "tools_deleted": 3,  # 2 toolset tools + 1 MCP tool
            "knowledge_deleted": 2,
            "edges_deleted": 13,  # 3 + 2 + 1 + 1 + 1 + 1 + 4
            "mcp_servers_deleted": 1,
        }

    @pytest.mark.asyncio
    async def test_skips_optional_deletes_when_ids_empty(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"knowledge_ids": []}],  # step 1
                [{"rel_count": 0}],  # step 2
                [{"toolset_ids": []}],  # step 4
                [{"rel_count": 0}],  # step 8
                [{"tool_count": 0, "server_count": 0, "rel_count": 0}],  # step 9b: no MCP server
                [{"perm_count": 0}],  # step 10
                [{"agent_count": 0}],  # step 11 count
                [],  # detach delete
            ]
        )

        result = await neo4j_provider.hard_delete_all_agents()

        assert result == {
            "agents_deleted": 0,
            "toolsets_deleted": 0,
            "tools_deleted": 0,
            "knowledge_deleted": 0,
            "edges_deleted": 0,
            "mcp_servers_deleted": 0,
        }

    @pytest.mark.asyncio
    async def test_returns_zero_counts_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("db fail"))

        result = await neo4j_provider.hard_delete_all_agents()

        assert result == {
            "agents_deleted": 0,
            "toolsets_deleted": 0,
            "tools_deleted": 0,
            "knowledge_deleted": 0,
            "edges_deleted": 0,
            "mcp_servers_deleted": 0,
        }


class TestDocumentOperations:
    @pytest.mark.asyncio
    async def test_get_document_returns_transformed_doc(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"n": {"id": "doc1", "name": "Doc"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "doc1", "name": "Doc"})  # type: ignore[method-assign]

        result = await neo4j_provider.get_document("doc1", "apps", transaction="txn-doc")

        assert result == {"_key": "doc1", "name": "Doc"}
        neo4j_provider.client.execute_query.assert_awaited_once()
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"key": "doc1"}
        assert kwargs["txn_id"] == "txn-doc"

    @pytest.mark.asyncio
    async def test_get_document_returns_none_when_missing(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.get_document("missing", "apps")

        assert result is None

    @pytest.mark.asyncio
    async def test_get_document_returns_none_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("db fail"))

        result = await neo4j_provider.get_document("doc1", "apps")

        assert result is None

    @pytest.mark.asyncio
    async def test_a_failed_lookup_raises_when_the_caller_asks(self, neo4j_provider: Neo4jProvider):
        """None reads as "no such document", so callers acting on that need the truth."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("db fail"))

        with pytest.raises(RuntimeError, match="db fail"):
            await neo4j_provider.get_document("doc1", "apps", raise_on_error=True)

    @pytest.mark.asyncio
    async def test_a_missing_document_is_still_none_when_raising(self, neo4j_provider: Neo4jProvider):
        """Asking for failures to be raised must not turn absence into one."""
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        assert await neo4j_provider.get_document("missing", "apps", raise_on_error=True) is None

    @pytest.mark.asyncio
    async def test_get_all_documents_returns_transformed_list(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"n": {"id": "d1", "name": "A"}}, {"n": {"id": "d2", "name": "B"}}]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda node, _collection: {"_key": node["id"], "name": node["name"]}
        )

        result = await neo4j_provider.get_all_documents("apps", transaction="txn-all-docs")

        assert result == [{"_key": "d1", "name": "A"}, {"_key": "d2", "name": "B"}]

    @pytest.mark.asyncio
    async def test_get_all_documents_returns_empty_on_no_rows(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.get_all_documents("apps")

        assert result == []

    @pytest.mark.asyncio
    async def test_get_all_documents_returns_empty_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("db fail"))

        result = await neo4j_provider.get_all_documents("apps")

        assert result == []


class TestNodeOperations:
    @pytest.mark.asyncio
    async def test_batch_upsert_nodes_returns_true_for_empty_input(self, neo4j_provider: Neo4jProvider):
        result = await neo4j_provider.batch_upsert_nodes([], "apps")
        assert result is True

    @pytest.mark.asyncio
    async def test_batch_upsert_nodes_converts_and_validates_and_executes(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider._arango_to_neo4j_node = MagicMock(  # type: ignore[method-assign]
            side_effect=[{"_key": "n1", "name": "A"}, {"id": "n2", "name": "B"}]
        )
        neo4j_provider.validator.validate_node_upsert = MagicMock(return_value=[])
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"id": "n1"}, {"id": "n2"}])

        result = await neo4j_provider.batch_upsert_nodes(
            [{"_key": "n1", "name": "A"}, {"id": "n2", "name": "B"}],
            "apps",
            transaction="txn-bu",
        )

        assert result is True
        neo4j_provider.client.execute_query.assert_awaited_once()
        params = neo4j_provider.client.execute_query.await_args.kwargs["parameters"]
        assert params["nodes"][0]["id"] == "n1"  # derived from _key
        assert params["nodes"][1]["id"] == "n2"

    @pytest.mark.asyncio
    async def test_batch_upsert_nodes_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider._arango_to_neo4j_node = MagicMock(return_value={"id": "n1"})  # type: ignore[method-assign]
        neo4j_provider.validator.validate_node_upsert = MagicMock(side_effect=RuntimeError("invalid"))

        with pytest.raises(RuntimeError, match="invalid"):
            await neo4j_provider.batch_upsert_nodes([{"id": "n1"}], "apps")

    @pytest.mark.asyncio
    async def test_delete_nodes_returns_true_for_empty_keys(self, neo4j_provider: Neo4jProvider):
        result = await neo4j_provider.delete_nodes([], "apps")
        assert result is True

    @pytest.mark.asyncio
    async def test_delete_nodes_returns_true_when_all_deleted(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 2}])

        result = await neo4j_provider.delete_nodes(["k1", "k2"], "apps", transaction="txn-delnodes")

        assert result is True
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"keys": ["k1", "k2"]}
        assert kwargs["txn_id"] == "txn-delnodes"

    @pytest.mark.asyncio
    async def test_delete_nodes_returns_false_when_partial_delete(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 1}])

        result = await neo4j_provider.delete_nodes(["k1", "k2"], "apps")

        assert result is False

    @pytest.mark.asyncio
    async def test_delete_nodes_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("db fail"))

        with pytest.raises(RuntimeError, match="db fail"):
            await neo4j_provider.delete_nodes(["k1"], "apps")

    @pytest.mark.asyncio
    async def test_update_node_returns_true_when_row_found(self, neo4j_provider: Neo4jProvider):
        neo4j_provider._arango_to_neo4j_node = MagicMock(return_value={"name": "Updated"})  # type: ignore[method-assign]
        neo4j_provider.validator.validate_node_update = MagicMock()
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"n": {"id": "k1"}}])

        result = await neo4j_provider.update_node("k1", "apps", {"name": "Updated"}, transaction="txn-upd")

        assert result is True
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"key": "k1", "updates": {"name": "Updated"}}
        assert kwargs["txn_id"] == "txn-upd"

    @pytest.mark.asyncio
    async def test_update_node_returns_false_when_no_rows(self, neo4j_provider: Neo4jProvider):
        neo4j_provider._arango_to_neo4j_node = MagicMock(return_value={"name": "Updated"})  # type: ignore[method-assign]
        neo4j_provider.validator.validate_node_update = MagicMock()
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.update_node("k1", "apps", {"name": "Updated"})

        assert result is False

    @pytest.mark.asyncio
    async def test_update_node_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider._arango_to_neo4j_node = MagicMock(return_value={"name": "Updated"})  # type: ignore[method-assign]
        neo4j_provider.validator.validate_node_update = MagicMock(side_effect=RuntimeError("invalid"))

        with pytest.raises(RuntimeError, match="invalid"):
            await neo4j_provider.update_node("k1", "apps", {"name": "Updated"})


class TestArangoToNeo4jNode:
    def test_keeps_none_so_updates_can_clear_properties(self, neo4j_provider: Neo4jProvider) -> None:
        converted = neo4j_provider._arango_to_neo4j_node(
            {
                "_key": "rec-1",
                "_id": "records/rec-1",
                "virtualRecordId": None,
                "metadata": {"k": "v"},
                "tags": [{"name": "a"}],
            },
            "records",
        )

        assert converted["id"] == "rec-1"
        assert "_id" not in converted
        assert converted["virtualRecordId"] is None
        assert converted["metadata"] == '{"k": "v"}'
        assert converted["tags"] == '[{"name": "a"}]'


class TestEdgeOperations:
    @pytest.mark.asyncio
    async def test_batch_create_edges_returns_true_for_empty_input(self, neo4j_provider: Neo4jProvider):
        result = await neo4j_provider.batch_create_edges([], "permission")
        assert result is True

    @pytest.mark.asyncio
    async def test_batch_create_edges_arango_format_success(self, neo4j_provider: Neo4jProvider):
        neo4j_provider._parse_arango_id = MagicMock(  # type: ignore[method-assign]
            side_effect=[("users", "u1"), ("agentInstances", "a1")]
        )
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"created": 1}])

        result = await neo4j_provider.batch_create_edges(
            [{"_from": "users/u1", "_to": "agentInstances/a1", "role": "READER"}],
            "permission",
            transaction="txn-e1",
        )

        assert result is True
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["txn_id"] == "txn-e1"
        assert kwargs["parameters"]["edges"][0]["from_key"] == "u1"
        assert kwargs["parameters"]["edges"][0]["to_key"] == "a1"
        assert kwargs["parameters"]["edges"][0]["props"]["role"] == "READER"

    @pytest.mark.asyncio
    async def test_batch_create_edges_generic_format_success(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"created": 1}])

        result = await neo4j_provider.batch_create_edges(
            [
                {
                    "from_id": "u1",
                    "to_id": "a1",
                    "from_collection": "users",
                    "to_collection": "agentInstances",
                    "type": "USER",
                }
            ],
            "permission",
        )

        assert result is True

    @pytest.mark.asyncio
    async def test_batch_create_edges_skips_invalid_entries_and_returns_true(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock()

        result = await neo4j_provider.batch_create_edges(
            [
                {"foo": "bar"},  # invalid
                {"from_id": "u1", "to_id": "a1", "from_collection": "", "to_collection": "agentInstances"},  # missing fields
            ],
            "permission",
        )

        assert result is True
        neo4j_provider.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_batch_create_edges_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("edge fail"))

        with pytest.raises(RuntimeError, match="edge fail"):
            await neo4j_provider.batch_create_edges(
                [{"from_id": "u1", "to_id": "a1", "from_collection": "users", "to_collection": "agentInstances"}],
                "permission",
            )

    @pytest.mark.asyncio
    async def test_get_edge_returns_edge_data_with_node_context(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"r": {"role": "READER", "type": "USER"}}])

        result = await neo4j_provider.get_edge(
            "u1", "users", "a1", "agentInstances", "permission", transaction="txn-ge"
        )

        assert result == {
            "role": "READER",
            "type": "USER",
            "from_id": "u1",
            "from_collection": "users",
            "to_id": "a1",
            "to_collection": "agentInstances",
        }

    @pytest.mark.asyncio
    async def test_get_edge_returns_none_when_missing(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.get_edge("u1", "users", "a1", "agentInstances", "permission")

        assert result is None

    @pytest.mark.asyncio
    async def test_get_edge_returns_none_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("db fail"))

        result = await neo4j_provider.get_edge("u1", "users", "a1", "agentInstances", "permission")

        assert result is None

    @pytest.mark.asyncio
    async def test_get_edge_raises_when_asked(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("db fail"))

        with pytest.raises(RuntimeError, match="db fail"):
            await neo4j_provider.get_edge(
                "u1", "users", "a1", "agentInstances", "permission", raise_on_error=True
            )

    @pytest.mark.asyncio
    async def test_delete_edge_returns_true_when_deleted(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 1}])

        result = await neo4j_provider.delete_edge("u1", "users", "a1", "agentInstances", "permission")

        assert result is True

    @pytest.mark.asyncio
    async def test_delete_edge_returns_false_when_not_deleted(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 0}])

        result = await neo4j_provider.delete_edge("u1", "users", "a1", "agentInstances", "permission")

        assert result is False

    @pytest.mark.asyncio
    async def test_delete_edge_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("delete fail"))

        with pytest.raises(RuntimeError, match="delete fail"):
            await neo4j_provider.delete_edge("u1", "users", "a1", "agentInstances", "permission")

    @pytest.mark.asyncio
    async def test_batch_delete_edges_returns_zero_for_empty_input(self, neo4j_provider: Neo4jProvider):
        result = await neo4j_provider.batch_delete_edges([], "permission")
        assert result == 0

    @pytest.mark.asyncio
    async def test_batch_delete_edges_returns_deleted_count(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 2}])

        result = await neo4j_provider.batch_delete_edges(
            [
                {"from_id": "u1", "to_id": "a1", "from_collection": "users", "to_collection": "agentInstances"},
                {"from_id": "u2", "to_id": "a2", "from_collection": "users", "to_collection": "agentInstances"},
            ],
            "permission",
        )

        assert result == 2

    @pytest.mark.asyncio
    async def test_batch_delete_edges_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("batch delete fail"))

        with pytest.raises(RuntimeError, match="batch delete fail"):
            await neo4j_provider.batch_delete_edges(
                [{"from_id": "u1", "to_id": "a1", "from_collection": "users", "to_collection": "agentInstances"}],
                "permission",
            )

    @pytest.mark.asyncio
    async def test_delete_edges_from_returns_count(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 3}])

        result = await neo4j_provider.delete_edges_from("u1", "users", "permission")

        assert result == 3

    @pytest.mark.asyncio
    async def test_delete_edges_to_returns_count(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 4}])

        result = await neo4j_provider.delete_edges_to("a1", "agentInstances", "permission")

        assert result == 4

    @pytest.mark.asyncio
    async def test_delete_edges_to_groups_returns_count(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 1}])

        result = await neo4j_provider.delete_edges_to_groups("u1", "users", "permission")

        assert result == 1

    @pytest.mark.asyncio
    async def test_delete_edges_between_collections_returns_count(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 5}])

        result = await neo4j_provider.delete_edges_between_collections(
            "u1", "users", "permission", "agentInstances"
        )

        assert result == 5


class TestAdvancedEdgeOperations:
    @pytest.mark.asyncio
    async def test_batch_create_entity_relations_empty_input_returns_true(
        self, neo4j_provider: Neo4jProvider
    ):
        result = await neo4j_provider.batch_create_entity_relations([])
        assert result is True

    @pytest.mark.asyncio
    async def test_batch_create_entity_relations_success_with_arango_and_generic_formats(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider._parse_arango_id = MagicMock(  # type: ignore[method-assign]
            side_effect=[("users", "u1"), ("records", "r1")]
        )
        note_read = [{"app": "a1", "added": ["TICKET:ASSIGNED_TO", "TICKET:CREATED_BY"]}]
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[note_read, [], [{"created": 1}], [{"created": 1}]])

        result = await neo4j_provider.batch_create_entity_relations(
            [
                {
                    "_from": "users/u1", "_to": "records/r1", "edgeType": "ASSIGNED_TO", "weight": 10,
                    "createdAtTimestamp": 1,
                },
                {
                    "from_id": "u2",
                    "to_id": "r2",
                    "from_collection": "users",
                    "to_collection": "records",
                    "edgeType": "CREATED_BY",
                    "weight": 20,
                    "createdAtTimestamp": 1,
                },
            ],
            transaction="txn-er",
        )

        assert result is True
        # The role carriers of both records are read and added first, then one statement per (labels, edgeType) group.
        read, add, *edges = neo4j_provider.client.execute_query.await_args_list
        assert [c.args[0] for c in (read, add)] == [neo4j_provider._NEW_ROLE_CARRIERS, neo4j_provider._ADD_ROLE_CARRIERS]
        assert read.kwargs["parameters"]["probes"] == [
            {"rid": "r1", "edge": "ASSIGNED_TO"}, {"rid": "r2", "edge": "CREATED_BY"},
        ]
        assert add.kwargs["parameters"]["notes"] == [{"app": "a1", "props": {
            "roleCarrier:TICKET:ASSIGNED_TO": True, "roleCarrier:TICKET:CREATED_BY": True}}]
        assert read.kwargs["txn_id"] == add.kwargs["txn_id"] == "txn-er"
        assert len(edges) == 2 and all("MERGE (from)-[r:" in c.args[0] for c in edges)

    @pytest.mark.asyncio
    async def test_batch_create_entity_relations_on_its_own_notes_the_role_before_writing_the_edge(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[[], [{"created": 1}]])

        await neo4j_provider.batch_create_entity_relations([
            {"from_id": "r1", "to_id": "u1", "from_collection": "records", "to_collection": "users",
             "edgeType": "ASSIGNED_TO", "createdAtTimestamp": 1},
        ])

        first, edge = neo4j_provider.client.execute_query.await_args_list
        assert first.args[0] == neo4j_provider._NEW_ROLE_CARRIERS
        assert first.kwargs["parameters"]["probes"] == [{"rid": "r1", "edge": "ASSIGNED_TO"}]
        assert "MERGE (from)-[r:" in edge.args[0]

    @pytest.mark.asyncio
    async def test_batch_create_entity_relations_skips_invalid_edges(
        self, neo4j_provider: Neo4jProvider, monkeypatch
    ):
        # Schema validation rejects the edge with no edgeType before the skip logic runs (see
        # test_neo4j_review_fixes.py); with it off, the skip is what this test is about.
        monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")
        neo4j_provider.client.execute_query = AsyncMock()

        result = await neo4j_provider.batch_create_entity_relations(
            [
                {"foo": "bar"},  # missing _from/_to and from_id/to_id
                {
                    "from_id": "u1",
                    "to_id": "r1",
                    "from_collection": "users",
                    "to_collection": "records",
                    # missing edgeType
                },
            ]
        )

        assert result is True
        neo4j_provider.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_batch_create_entity_relations_raises_on_exception(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("relation fail"))

        with pytest.raises(RuntimeError, match="relation fail"):
            await neo4j_provider.batch_create_entity_relations(
                [
                    {
                        "from_id": "u1",
                        "to_id": "r1",
                        "from_collection": "users",
                        "to_collection": "records",
                        "edgeType": "ASSIGNED_TO",
                        "createdAtTimestamp": 1,
                    }
                ]
            )

    @pytest.mark.asyncio
    async def test_delete_nodes_and_edges_no_keys_is_noop(self, neo4j_provider: Neo4jProvider):
        await neo4j_provider.delete_nodes_and_edges([], "records")
        neo4j_provider.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delete_nodes_and_edges_executes_query(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 2}])

        await neo4j_provider.delete_nodes_and_edges(["r1", "r2"], "records", transaction="txn-delne")

        # Record deletes go through _delete_records_with_their_types (type nodes too).
        neo4j_provider.client.execute_query.assert_awaited_once()
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        params = kwargs["parameters"]
        assert params["record_ids"] == ["r1", "r2"]
        # The same statement gives a token to every link key the records lived at.
        assert set(params) == {"record_ids", "link_token", "link_now"}
        assert kwargs["txn_id"] == "txn-delne"
        assert "IS_OF_TYPE" in neo4j_provider.client.execute_query.await_args.args[0]

    @pytest.mark.asyncio
    async def test_delete_nodes_and_edges_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("delete nodes fail"))

        with pytest.raises(RuntimeError, match="delete nodes fail"):
            await neo4j_provider.delete_nodes_and_edges(["r1"], "records")

    @pytest.mark.asyncio
    async def test_delete_all_edges_for_node_returns_zero_when_parse_fails(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider._parse_arango_id = MagicMock(return_value=("", ""))  # type: ignore[method-assign]

        result = await neo4j_provider.delete_all_edges_for_node("bad-key", "permission")

        assert result == 0
        neo4j_provider.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_delete_all_edges_for_node_returns_deleted_count(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider._parse_arango_id = MagicMock(return_value=("users", "u1"))  # type: ignore[method-assign]
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 4}])

        result = await neo4j_provider.delete_all_edges_for_node("users/u1", "permission", transaction="txn-dea")

        assert result == 4
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"key": "u1"}
        assert kwargs["txn_id"] == "txn-dea"

    @pytest.mark.asyncio
    async def test_delete_all_edges_for_node_returns_zero_when_no_rows(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider._parse_arango_id = MagicMock(return_value=("users", "u1"))  # type: ignore[method-assign]
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.delete_all_edges_for_node("users/u1", "permission")

        assert result == 0

    @pytest.mark.asyncio
    async def test_delete_all_edges_for_node_raises_on_exception(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider._parse_arango_id = MagicMock(return_value=("users", "u1"))  # type: ignore[method-assign]
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("delete edges fail"))

        with pytest.raises(RuntimeError, match="delete edges fail"):
            await neo4j_provider.delete_all_edges_for_node("users/u1", "permission")


class TestQueryAndFilterHelpers:
    @pytest.mark.asyncio
    async def test_execute_query_passes_bind_vars_and_txn(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"x": 1}])

        result = await neo4j_provider.execute_query(
            "MATCH (n) RETURN n", bind_vars={"k": "v"}, transaction="txn-q1"
        )

        assert result == [{"x": 1}]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"k": "v"}
        assert kwargs["txn_id"] == "txn-q1"

    @pytest.mark.asyncio
    async def test_execute_query_uses_empty_dict_when_bind_vars_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider.execute_query("MATCH (n) RETURN n")

        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {}

    @pytest.mark.asyncio
    async def test_execute_query_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("query fail"))

        with pytest.raises(RuntimeError, match="query fail"):
            await neo4j_provider.execute_query("MATCH (n) RETURN n")

    @pytest.mark.asyncio
    async def test_get_nodes_by_filters_with_return_fields(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"id": "n1", "name": "A"}, {"id": "n2", "name": "B"}]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda node, _collection: {"_key": node.get("id"), "name": node.get("name")}
        )

        result = await neo4j_provider.get_nodes_by_filters(
            "apps",
            {"status": "ACTIVE", "deletedAt": None},
            return_fields=["id", "name"],
            transaction="txn-f1",
        )

        assert result == [{"_key": "n1", "name": "A"}, {"_key": "n2", "name": "B"}]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"status": "ACTIVE"}
        assert kwargs["txn_id"] == "txn-f1"
        assert kwargs["plain"] is True, "named fields are property values: the driver's per-value conversion is skipped"

    @pytest.mark.asyncio
    async def test_get_nodes_by_filters_projects_key_from_id(self, neo4j_provider: Neo4jProvider) -> None:
        """`_key` is stored as `id` on Neo4j nodes.

        Projecting it verbatim yields null for every row, which silently empties
        any caller that reads keys back -- block reconciliation among them.
        """
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"_key": "b1"}])

        result = await neo4j_provider.get_nodes_by_filters(
            "blocks", {"recordId": "rec-a"}, return_fields=["_key"]
        )

        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "n.id AS _key" in query
        assert "n._key AS _key" not in query
        assert result == [{"_key": "b1"}]

    @pytest.mark.asyncio
    async def test_get_nodes_by_filters_without_filters_returns_all(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"n": {"id": "n1", "name": "A"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "n1", "name": "A"})  # type: ignore[method-assign]

        result = await neo4j_provider.get_nodes_by_filters("apps", {})

        assert result == [{"_key": "n1", "name": "A"}]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["plain"] is False, "a whole node still needs the driver's conversion"

    @pytest.mark.asyncio
    async def test_get_nodes_by_filters_returns_empty_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("filters fail"))

        result = await neo4j_provider.get_nodes_by_filters("apps", {"status": "ACTIVE"})

        assert result == []

    @pytest.mark.asyncio
    async def test_get_nodes_by_filters_raises_when_asked(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("filters fail"))

        with pytest.raises(RuntimeError, match="filters fail"):
            await neo4j_provider.get_nodes_by_filters("apps", {"status": "ACTIVE"}, raise_on_error=True)

    @pytest.mark.asyncio
    async def test_get_edges_from_node_with_target_name_raises_when_asked(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("edges fail"))

        assert await neo4j_provider.get_edges_from_node_with_target_name("records/r1", "belongsTo") == []
        with pytest.raises(RuntimeError, match="edges fail"):
            await neo4j_provider.get_edges_from_node_with_target_name("records/r1", "belongsTo", raise_on_error=True)

    @pytest.mark.asyncio
    async def test_get_documents_by_status_returns_raw_nodes(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"n": {"id": "n1", "indexingStatus": "FAILED"}}]
        )

        result = await neo4j_provider.get_documents_by_status("records", "FAILED", transaction="txn-ds")

        assert result == [{"id": "n1", "indexingStatus": "FAILED"}]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"status": "FAILED"}
        assert kwargs["txn_id"] == "txn-ds"

    @pytest.mark.asyncio
    async def test_get_documents_by_status_returns_empty_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("status fail"))

        result = await neo4j_provider.get_documents_by_status("records", "FAILED")

        assert result == []

    @pytest.mark.asyncio
    async def test_get_nodes_by_field_in_with_return_fields(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"id": "n1", "name": "A"}, {"id": "n2", "name": "B"}]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda node, _collection, **_: {"_key": node.get("id"), "name": node.get("name")}
        )

        result = await neo4j_provider.get_nodes_by_field_in(
            "apps", "id", ["n1", "n2"], return_fields=["id", "name"], transaction="txn-in"
        )

        assert result == [{"_key": "n1", "name": "A"}, {"_key": "n2", "name": "B"}]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"values": ["n1", "n2"]}
        assert kwargs["txn_id"] == "txn-in"

    @pytest.mark.asyncio
    async def test_get_nodes_by_field_in_returns_empty_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("field in fail"))

        result = await neo4j_provider.get_nodes_by_field_in("apps", "id", ["n1"])

        assert result == []

    @pytest.mark.asyncio
    async def test_remove_nodes_by_field_returns_deleted_count(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 3}])

        result = await neo4j_provider.remove_nodes_by_field(
            "apps", "status", field_value="DELETED", transaction="txn-rm"
        )

        assert result == 3
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"value": "DELETED"}
        assert kwargs["txn_id"] == "txn-rm"

    @pytest.mark.asyncio
    async def test_remove_nodes_by_field_returns_zero_when_no_rows(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        result = await neo4j_provider.remove_nodes_by_field("apps", "status", field_value="DELETED")

        assert result == 0

    @pytest.mark.asyncio
    async def test_remove_nodes_by_field_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("remove fail"))

        with pytest.raises(RuntimeError, match="remove fail"):
            await neo4j_provider.remove_nodes_by_field("apps", "status", field_value="DELETED")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", ["_key", "_id", "id"])
    async def test_remove_nodes_by_field_refuses_a_key_field(self, neo4j_provider: Neo4jProvider, field: str) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"deleted": 1}])

        with pytest.raises(ValueError, match="delete_nodes"):
            await neo4j_provider.remove_nodes_by_field("virtualRecordToDocIdMapping", field, field_value="v1")

        neo4j_provider.client.execute_query.assert_not_awaited()


class TestTraversalAndRecordLookups:
    @pytest.mark.asyncio
    async def test_get_edges_to_node_maps_labels_to_collections(self, neo4j_provider: Neo4jProvider):
        neo4j_provider._parse_arango_id = MagicMock(return_value=("records", "r1"))  # type: ignore[method-assign]
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {
                    "r": {"edgeType": "PARENT_CHILD"},
                    "from_id": "r-parent",
                    "from_labels": ["Record"],
                    "to_id": "r1",
                    "to_labels": ["Record"],
                }
            ]
        )

        result = await neo4j_provider.get_edges_to_node("records/r1", "nodeRelations", transaction="txn-e2n")

        assert len(result) == 1
        assert result[0]["edgeType"] == "PARENT_CHILD"
        assert result[0]["from_id"] == "r-parent"
        assert result[0]["to_id"] == "r1"
        assert result[0]["from_collection"] != ""
        assert result[0]["to_collection"] != ""

    @pytest.mark.asyncio
    async def test_get_edges_to_node_returns_empty_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider._parse_arango_id = MagicMock(return_value=("records", "r1"))  # type: ignore[method-assign]
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("edges fail"))

        result = await neo4j_provider.get_edges_to_node("records/r1", "nodeRelations")

        assert result == []

    @pytest.mark.asyncio
    async def test_get_related_node_field_returns_values(self, neo4j_provider: Neo4jProvider):
        neo4j_provider._parse_arango_id = MagicMock(return_value=("records", "r1"))  # type: ignore[method-assign]
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"value": "A"}, {"value": "B"}])

        result = await neo4j_provider.get_related_node_field(
            "records/r1", "nodeRelations", "records", "recordName", direction="outbound"
        )

        assert result == ["A", "B"]

    @pytest.mark.asyncio
    async def test_get_related_node_field_returns_empty_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider._parse_arango_id = MagicMock(return_value=("records", "r1"))  # type: ignore[method-assign]
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("field fail"))

        result = await neo4j_provider.get_related_node_field(
            "records/r1", "nodeRelations", "records", "recordName"
        )

        assert result == []

    @pytest.mark.asyncio
    async def test_get_record_by_external_id_success(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"r": {"id": "r1", "recordType": "FILE"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "r1", "recordType": "FILE"})  # type: ignore[method-assign]

        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.Record.from_arango_base_record",
            return_value={"record": "ok"},
        ) as mock_from_base:
            result = await neo4j_provider.get_record_by_external_id("conn-1", "ext-1")

        assert result == {"record": "ok"}
        mock_from_base.assert_called_once()

    @pytest.mark.asyncio
    async def test_get_record_by_external_id_none_and_failure(self, neo4j_provider: Neo4jProvider):
        """None means no such record, and callers create one when told that."""
        from app.exceptions.graph_db_exceptions import GraphQueryError

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.get_record_by_external_id("conn-1", "ext-1") is None

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("ext fail"))
        with pytest.raises(GraphQueryError):
            await neo4j_provider.get_record_by_external_id("conn-1", "ext-1")

    @pytest.mark.asyncio
    async def test_a_record_that_will_not_rebuild_raises_the_same_way(self, neo4j_provider: Neo4jProvider):
        """A stored record the model rejects leaves the caller as unable to answer
        "does this exist?" as an unreachable database does, so it has to raise the
        same error -- and on both backends, not one."""
        from app.exceptions.graph_db_exceptions import GraphQueryError

        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"r": {"id": "r1"}}]  # nothing else the model needs
        )

        with pytest.raises(GraphQueryError):
            await neo4j_provider.get_record_by_external_id("conn-1", "ext-1")

    @pytest.mark.asyncio
    async def test_get_record_key_by_external_id(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"key": "r1"}])
        assert await neo4j_provider.get_record_key_by_external_id("ext-1", "conn-1") == "r1"

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.get_record_key_by_external_id("ext-1", "conn-1") is None

    @pytest.mark.asyncio
    async def test_get_records_by_virtual_record_id(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"record_key": "r1"}, {"record_key": "r2"}, {"record_key": None}]
        )

        result = await neo4j_provider.get_records_by_virtual_record_id(
            "vr-1", accessible_record_ids=["r1", "r2"]
        )

        assert result == ["r1", "r2"]

    @pytest.mark.asyncio
    async def test_get_records_by_virtual_record_id_returns_empty_on_exception(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("vr fail"))

        result = await neo4j_provider.get_records_by_virtual_record_id("vr-1")

        assert result == []

    @pytest.mark.asyncio
    async def test_get_record_by_path_returns_result_or_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"result": {"id": "r-final"}}])
        result = await neo4j_provider.get_record_by_path("conn-1", ["root", "child"], "rg-1")
        assert result == {"id": "r-final"}

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.get_record_by_path("conn-1", ["root"], "rg-1") is None

    @pytest.mark.asyncio
    async def test_get_record_by_path_raises_when_the_lookup_fails(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("path fail"))
        with pytest.raises(GraphQueryError):
            await neo4j_provider.get_record_by_path("conn-1", ["root"], "rg-1")

    @pytest.mark.asyncio
    async def test_get_records_by_status_returns_typed_records(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {"r": {"id": "r1", "recordType": "FILE"}, "typeDoc": {"id": "f1"}},
                {"r": {"id": "r2", "recordType": "MAIL"}, "typeDoc": {"id": "m1"}},
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(side_effect=lambda n, _c: n)  # type: ignore[method-assign]
        neo4j_provider._create_typed_record_from_neo4j = MagicMock(  # type: ignore[method-assign]
            side_effect=[{"typed": "file"}, {"typed": "mail"}]
        )

        result = await neo4j_provider.get_records_by_status(
            "org-1", "conn-1", ["FAILED"], limit=10, offset=0
        )

        assert result == [{"typed": "file"}, {"typed": "mail"}]

    @pytest.mark.asyncio
    async def test_get_records_by_status_raises_on_query_failure(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("status2 fail"))

        with pytest.raises(GraphQueryError):
            await neo4j_provider.get_records_by_status("org-1", "conn-1", ["FAILED"])

    @pytest.mark.asyncio
    async def test_a_broken_row_is_not_reported_as_an_unreadable_listing(self, neo4j_provider: Neo4jProvider):
        """A bug converting a row is a bug, not a database that could not be read.

        Callers treat GraphQueryError as "try again later" - the rebuild turns it
        into a 409 - which would bury a crash in our own conversion code.
        """
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"r": object()}])

        with pytest.raises(TypeError):
            await neo4j_provider.get_records_by_status("org-1", "conn-1", ["FAILED"])

    @pytest.mark.asyncio
    async def test_record_group_lookup_raises_on_query_failure(self, neo4j_provider: Neo4jProvider):
        """None means no such group, so a failure must not answer None.

        Callers create a record group when they are told None; on a database
        blip that quietly makes a duplicate, and the folder-scope cleanup reads
        it as an empty bucket and marks the scope clean.
        """
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("connection refused"))

        with pytest.raises(GraphQueryError):
            await neo4j_provider.get_record_group_by_external_id("conn-1", "bucket-a")

    @pytest.mark.asyncio
    async def test_get_records_by_parent_success_and_record_type_filter(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"record": {"id": "r1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "r1"})  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.Record.from_arango_base_record",
            return_value={"record": "converted"},
        ):
            result = await neo4j_provider.get_records_by_parent(
                "conn-1", "parent-ext-1", record_type="FILE", transaction="txn-rbp"
            )

        assert result == [{"record": "converted"}]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"]["record_type"] == "FILE"
        assert kwargs["txn_id"] == "txn-rbp"

    @pytest.mark.asyncio
    async def test_get_records_by_parent_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("parent fail"))

        with pytest.raises(RuntimeError, match="parent fail"):
            await neo4j_provider.get_records_by_parent("conn-1", "parent-ext-1")

    @pytest.mark.asyncio
    async def test_get_records_by_record_type_success(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"record": {"id": "r1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "r1"})  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.Record.from_arango_base_record",
            return_value={"record": "converted"},
        ):
            result = await neo4j_provider.get_records_by_record_type(
                "conn-1", "DATABASE", transaction="txn-type"
            )

        assert result == [{"record": "converted"}]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"]["record_type"] == "DATABASE"
        assert kwargs["txn_id"] == "txn-type"

    @pytest.mark.asyncio
    async def test_get_records_by_record_type_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("type fail"))

        with pytest.raises(RuntimeError, match="type fail"):
            await neo4j_provider.get_records_by_record_type("conn-1", "DATABASE")

    @pytest.mark.asyncio
    async def test_get_records_by_record_group_validates_depth(self, neo4j_provider: Neo4jProvider):
        result = await neo4j_provider.get_records_by_record_group("rg-1", "conn-1", "org-1", depth=-2)
        assert result == []

    @pytest.mark.asyncio
    async def test_get_records_by_record_group_success_with_limit_offset(self, neo4j_provider: Neo4jProvider):
        neo4j_provider._get_permission_role_cypher = MagicMock(return_value="WITH 'OWNER' as permission_role")  # type: ignore[method-assign]
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"record": {"id": "r1"}, "typeDoc": {"id": "f1"}}]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(side_effect=lambda n, _c: n)  # type: ignore[method-assign]
        neo4j_provider._create_typed_record_from_neo4j = MagicMock(return_value={"typed": "record"})  # type: ignore[method-assign]

        result = await neo4j_provider.get_records_by_record_group(
            "rg-1",
            "conn-1",
            "org-1",
            depth=1,
            user_key="u1",
            limit=10,
            offset=5,
            transaction="txn-rg",
        )

        assert result == [{"typed": "record"}]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"]["limit"] == 10
        assert kwargs["parameters"]["offset"] == 5
        assert kwargs["txn_id"] == "txn-rg"

    @pytest.mark.asyncio
    async def test_get_records_by_parent_record_validates_depth(self, neo4j_provider: Neo4jProvider):
        result = await neo4j_provider.get_records_by_parent_record(
            "rec-1", "conn-1", "org-1", depth=-2
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_get_records_by_parent_record_success(self, neo4j_provider: Neo4jProvider):
        neo4j_provider._get_permission_role_cypher = MagicMock(return_value="WITH 'OWNER' as permission_role")  # type: ignore[method-assign]
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"record": {"id": "r1"}, "typeDoc": {"id": "f1"}}]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(side_effect=lambda n, _c: n)  # type: ignore[method-assign]
        neo4j_provider._create_typed_record_from_neo4j = MagicMock(return_value={"typed": "child"})  # type: ignore[method-assign]

        result = await neo4j_provider.get_records_by_parent_record(
            "rec-1", "conn-1", "org-1", depth=1, user_key="u1"
        )

        assert result == [{"typed": "child"}]

    @pytest.mark.asyncio
    async def test_get_record_by_issue_key_success_and_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"record": {"id": "r1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "r1"})  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.Record.from_arango_base_record",
            return_value={"issue": "record"},
        ):
            found = await neo4j_provider.get_record_by_issue_key("conn-1", "PROJ-123")
        assert found == {"issue": "record"}

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        missing = await neo4j_provider.get_record_by_issue_key("conn-1", "PROJ-999")
        assert missing is None

    @pytest.mark.asyncio
    async def test_get_record_by_conversation_index_success_and_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"r": {"id": "r1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "r1"})  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.Record.from_arango_base_record",
            return_value={"mail": "record"},
        ):
            found = await neo4j_provider.get_record_by_conversation_index(
                "conn-1", "conv-1", "thread-1", "org-1", "user-1"
            )
        assert found == {"mail": "record"}

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        missing = await neo4j_provider.get_record_by_conversation_index(
            "conn-1", "conv-1", "thread-1", "org-1", "user-1"
        )
        assert missing is None

    @pytest.mark.asyncio
    async def test_get_record_path_success_and_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"file_path": "root/folder/file"}])
        assert await neo4j_provider.get_record_path("r1") == "root/folder/file"

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.get_record_path("r1") is None

    @pytest.mark.asyncio
    async def test_record_group_and_file_lookup_helpers(self, neo4j_provider: Neo4jProvider):
        # get_record_group_by_external_id
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"rg": {"id": "rg1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "rg1"})  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.RecordGroup.from_arango_base_record_group",
            return_value={"group": "ok"},
        ):
            rg = await neo4j_provider.get_record_group_by_external_id("conn-1", "ext-rg")
        assert rg == {"group": "ok"}

        # get_record_group_by_id delegates to get_document
        neo4j_provider.get_document = AsyncMock(return_value={"_key": "rg1"})  # type: ignore[method-assign]
        rg_id = await neo4j_provider.get_record_group_by_id("rg1")
        assert rg_id == {"_key": "rg1"}

        # get_file_record_by_id success
        neo4j_provider.get_document = AsyncMock(side_effect=[{"_key": "f1"}, {"_key": "r1"}])  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.FileRecord.from_arango_record",
            return_value={"fileRecord": "ok"},
        ):
            fr = await neo4j_provider.get_file_record_by_id("r1")
        assert fr == {"fileRecord": "ok"}

        # get_file_record_by_id missing file or record
        neo4j_provider.get_document = AsyncMock(side_effect=[None])  # type: ignore[method-assign]
        assert await neo4j_provider.get_file_record_by_id("r1") is None

    @pytest.mark.asyncio
    async def test_get_file_record_by_id_answers_none_only_when_nothing_is_stored(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.get_file_record_by_id("r1") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failing_read", [0, 1], ids=["file node", "record node"])
    async def test_get_file_record_by_id_raises_when_a_read_fails(self, neo4j_provider: Neo4jProvider, failing_read: int) -> None:
        # Through the real get_document: it swallows failures unless asked to raise.
        results: list[object] = [[{"n": {"id": "r1"}}], [{"n": {"id": "r1"}}]]
        results[failing_read] = Exception("neo4j unavailable")
        neo4j_provider.client.execute_query = AsyncMock(side_effect=results)
        with pytest.raises(GraphQueryError, match="r1"):
            await neo4j_provider.get_file_record_by_id("r1")


def _neo4j_group(key: str = "g1", email: str = "sales@example.com") -> dict:
    return {
        "id": key, "name": "Sales", "externalGroupId": email, "connectorName": "DRIVE WORKSPACE",
        "connectorId": "c1", "orgId": "o1", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }


class TestGetGroupsWithPermissionToNode:
    @pytest.mark.asyncio
    async def test_returns_the_groups_with_an_edge_to_the_node(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"g": _neo4j_group()}])
        groups = await neo4j_provider.get_groups_with_permission_to_node("records/r1", "records", transaction="t1")
        assert [(g.id, g.source_user_group_id) for g in groups] == [("g1", "sales@example.com")]
        call = neo4j_provider.client.execute_query.call_args
        assert call.kwargs["parameters"] == {"node_key": "r1"}
        assert call.kwargs["txn_id"] == "t1"
        assert "(g:Group)-[r:PERMISSION]->(n)" in call.args[0]

    @pytest.mark.asyncio
    async def test_a_failed_read_answers_empty_unless_asked_to_raise(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("down"))
        assert await neo4j_provider.get_groups_with_permission_to_node("r1", "records") == []
        with pytest.raises(RuntimeError):
            await neo4j_provider.get_groups_with_permission_to_node("r1", "records", raise_on_error=True)


class TestUsersWithPermissionToNodeStartOnALabel:
    """The permission lookups find their start node by label, so Neo4j seeks it on the unique `id` index. Without a
    label the planner read every node in the graph on each call (an AllNodesScan, about 1 s at 500k nodes)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["get_users_with_permission_to_node", "get_first_user_with_permission_to_node"])
    @pytest.mark.parametrize(("node_key", "collection", "label"), [
        ("r1", "records", "Record"),
        ("records/r1", "records", "Record"),
        ("r1", "recordGroups", "RecordGroup"),
        ("r1", "groups", "Group"),
        ("records/r1", "permission", "Record"),
    ])
    async def test_the_start_node_is_matched_on_its_label(
        self, neo4j_provider: Neo4jProvider, method: str, node_key: str, collection: str, label: str,
    ) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await getattr(neo4j_provider, method)(node_key, collection)
        call = neo4j_provider.client.execute_query.call_args
        assert f"MATCH (start:{label} {{id: $node_key}})" in call.args[0]
        assert "WHERE start.id" not in call.args[0]
        assert call.kwargs["parameters"] == {"node_key": "r1"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["get_users_with_permission_to_node", "get_first_user_with_permission_to_node"])
    async def test_a_collection_with_no_node_label_still_finds_the_node(self, neo4j_provider: Neo4jProvider, method: str) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await getattr(neo4j_provider, method)("r1")      # the default collection is the permission edge collection
        query = neo4j_provider.client.execute_query.call_args.args[0]
        assert "MATCH (start) WHERE start.id = $node_key" in query


class TestUserAndOrganizationLookups:
    @pytest.mark.asyncio
    async def test_get_user_by_email_in_an_org_reads_only_that_orgs_users(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.get_user_by_email("a@x.com", org_id="org-1")
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "u.orgId = $org_id" in query
        assert neo4j_provider.client.execute_query.await_args.kwargs["parameters"] == {"email": "a@x.com", "org_id": "org-1"}

        with pytest.raises(TypeError):      # no unscoped read: an address is unique only within an org
            await neo4j_provider.get_user_by_email("a@x.com")  # type: ignore[call-arg]

    @pytest.mark.asyncio
    async def test_get_user_by_email_success_and_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"u": {"id": "u1", "email": "a@x.com"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "u1", "email": "a@x.com"})  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.User.from_arango_user",
            return_value={"user": "ok"},
        ):
            found = await neo4j_provider.get_user_by_email("a@x.com", transaction="txn-ue", org_id="org-1")
        assert found == {"user": "ok"}

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.get_user_by_email("missing@x.com", org_id="org-1") is None

    @pytest.mark.asyncio
    async def test_get_user_by_source_id_success_and_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"u": {"id": "u1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "u1"})  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.User.from_arango_user",
            return_value={"user": "ok"},
        ):
            found = await neo4j_provider.get_user_by_source_id("src-1", "conn-1")
        assert found == {"user": "ok"}

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.get_user_by_source_id("src-missing", "conn-1") is None
        assert await neo4j_provider.get_user_by_source_id("src-missing", "conn-1", raise_on_error=True) is None

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("source id fail"))
        assert await neo4j_provider.get_user_by_source_id("src-1", "conn-1") is None
        with pytest.raises(RuntimeError):
            await neo4j_provider.get_user_by_source_id("src-1", "conn-1", raise_on_error=True)

    @pytest.mark.asyncio
    async def test_get_user_by_user_id_success_and_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"u": {"id": "u1", "userId": "uid1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "u1", "userId": "uid1"})  # type: ignore[method-assign]
        assert await neo4j_provider.get_user_by_user_id("uid1") == {"_key": "u1", "userId": "uid1"}

        del neo4j_provider._neo4j_to_arango_node  # back to the real conversion
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"u": {"id": "u1", "userId": "uid1", "khScope": "s"}}]
        )
        assert await neo4j_provider.get_user_by_user_id("uid1") == {
            "id": "u1", "userId": "uid1", "_key": "u1", "_id": "users/u1",
        }
        call = neo4j_provider.client.execute_query.await_args
        assert "RETURN u {.*} AS u" in call.args[0]
        assert call.kwargs["plain"] is True

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.get_user_by_user_id("missing") is None

    @pytest.mark.asyncio
    async def test_get_users_active_filter_and_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"u": {"id": "u1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "u1"})  # type: ignore[method-assign]

        active_users = await neo4j_provider.get_users("org-1", active=True)
        assert active_users == [{"_key": "u1"}]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"]["active"] is True

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("users fail"))
        assert await neo4j_provider.get_users("org-1", active=False) == []

    @pytest.mark.asyncio
    async def test_get_app_user_by_email_success_and_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"u": {"id": "u1"}, "sourceUserId": "src-1"}]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "u1"})  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.AppUser.from_arango_user",
            return_value={"appUser": "ok"},
        ):
            found = await neo4j_provider.get_app_user_by_email("a@x.com", "conn-1")
        assert found == {"appUser": "ok"}

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.get_app_user_by_email("missing@x.com", "conn-1") is None

    @pytest.mark.asyncio
    async def test_get_app_users_success_and_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"u": {"id": "u1"}, "sourceUserId": "src-1", "appName": "jira"}]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "u1"})  # type: ignore[method-assign]

        users = await neo4j_provider.get_app_users("org-1", "conn-1")
        assert users == [{"_key": "u1", "sourceUserId": "src-1", "appName": "JIRA"}]

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("app users fail"))
        assert await neo4j_provider.get_app_users("org-1", "conn-1") == []
        with pytest.raises(RuntimeError):
            await neo4j_provider.get_app_users("org-1", "conn-1", raise_on_error=True)

    @pytest.mark.asyncio
    async def test_get_user_group_by_external_id_success_and_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"g": {"id": "g1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "g1"})  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.AppUserGroup.from_arango_base_user_group",
            return_value={"group": "ok"},
        ):
            found = await neo4j_provider.get_user_group_by_external_id("conn-1", "ext-g")
        assert found == {"group": "ok"}

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.get_user_group_by_external_id("conn-1", "missing") is None

    @pytest.mark.asyncio
    async def test_get_user_groups_success_and_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"g": {"id": "g1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "g1"})  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.AppUserGroup.from_arango_base_user_group",
            return_value={"group": "ok"},
        ):
            groups = await neo4j_provider.get_user_groups("conn-1", "org-1")
        assert groups == [{"group": "ok"}]

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("groups fail"))
        assert await neo4j_provider.get_user_groups("conn-1", "org-1") == []
        with pytest.raises(RuntimeError, match="groups fail"):
            await neo4j_provider.get_user_groups("conn-1", "org-1", raise_on_error=True)

    @pytest.mark.asyncio
    async def test_get_app_role_by_external_id_success_and_none(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"r": {"id": "role1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "role1"})  # type: ignore[method-assign]
        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.AppRole.from_arango_base_role",
            return_value={"role": "ok"},
        ):
            found = await neo4j_provider.get_app_role_by_external_id("conn-1", "ext-role")
        assert found == {"role": "ok"}

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.get_app_role_by_external_id("conn-1", "missing") is None

    @pytest.mark.asyncio
    async def test_get_all_orgs_active_and_all(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"o": {"id": "org1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "org1"})  # type: ignore[method-assign]

        active_orgs = await neo4j_provider.get_all_orgs(active=True, transaction="txn-orgs")
        assert active_orgs == [{"_key": "org1"}]

        all_orgs = await neo4j_provider.get_all_orgs(active=False)
        assert all_orgs == [{"_key": "org1"}]

    @pytest.mark.asyncio
    async def test_get_org_apps_success_and_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"app": {"id": "app1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "app1"})  # type: ignore[method-assign]

        apps = await neo4j_provider.get_org_apps("org-1")
        assert apps == [{"_key": "app1"}]
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "app.isActive = true" in query
        # A property map read as plain rows, not a node the driver converts.
        assert "RETURN app {.*} AS app" in query
        assert neo4j_provider.client.execute_query.await_args.kwargs["plain"] is True

        apps_all = await neo4j_provider.get_org_apps("org-1", active_only=False)
        query_all = neo4j_provider.client.execute_query.await_args.args[0]
        assert "app.isActive = true" not in query_all
        assert apps_all == [{"_key": "app1"}]

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("apps fail"))
        assert await neo4j_provider.get_org_apps("org-1") == []

        del neo4j_provider._neo4j_to_arango_node  # back to the real conversion
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"app": {"id": "app1", "type": "KB"}}])
        assert await neo4j_provider.get_org_apps("org-1") == [
            {"id": "app1", "type": "KB", "_key": "app1", "_id": "apps/app1"},
        ]

    @pytest.mark.asyncio
    async def test_a_record_without_an_indexing_status_is_not_excluded(self, neo4j_provider: Neo4jProvider) -> None:
        # NOT (null IN list) is null in Cypher, which drops the row; ArangoDB's NOT IN keeps it.
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.get_records_by_status(
            "org-1", "app-1", ["FAILED"], exclude_statuses=["IN_PROGRESS"], status_field="extractionStatus"
        )
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "NOT coalesce(r.indexingStatus, '') IN $exclude_statuses" in query
        assert "r.extractionStatus IN $status_filters" in query

        await neo4j_provider.reset_indexing_status_for_connector(
            "app-1", "NOT_STARTED", exclude_statuses=["IN_PROGRESS"]
        )
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "NOT coalesce(n.indexingStatus, '') IN $exclude_statuses" in query

    @pytest.mark.asyncio
    async def test_reset_indexing_status_for_connector(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.reset_indexing_status_for_connector(
            "app-1", "NOT_STARTED", exclude_statuses=["IN_PROGRESS"]
        )
        query = neo4j_provider.client.execute_query.await_args.args[0]
        params = neo4j_provider.client.execute_query.await_args.kwargs["parameters"]
        assert "n.connectorId = $connector_id" in query
        assert params["connector_id"] == "app-1"
        assert params["status"] == "NOT_STARTED"
        assert params["exclude_statuses"] == ["IN_PROGRESS"]
        assert "n.reason" not in query

    @pytest.mark.asyncio
    async def test_reset_indexing_status_locks_each_record_before_it_reads_the_run_fields(self, neo4j_provider: Neo4jProvider) -> None:
        """The run fields (attempt count, first queued) are read after the write lock is held, and the status filters are checked again then."""
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.reset_indexing_status_for_connector("app-1", "NOT_STARTED", exclude_statuses=["IN_PROGRESS"])
        query = neo4j_provider.client.execute_query.await_args.args[0]
        lock = query.index("SET n.matchLock = true")
        assert lock < query.index("n.indexingStatus AS _st") < query.index("SET n.indexingStatus = $status")
        assert query.index("NOT coalesce(n.indexingStatus, '') IN $exclude_statuses", lock) > lock

    @pytest.mark.asyncio
    async def test_reset_indexing_status_limited_to_statuses_with_a_reason(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.reset_indexing_status_for_connector(
            "app-1", "AUTO_INDEX_OFF", only_statuses=["QUEUED"], reason="off"
        )
        query = neo4j_provider.client.execute_query.await_args.args[0]
        params = neo4j_provider.client.execute_query.await_args.kwargs["parameters"]
        assert "n.indexingStatus IN $only_statuses" in query
        assert "n.reason = $reason" in query
        assert params["only_statuses"] == ["QUEUED"]
        assert params["reason"] == "off"
        assert "isDeleted" not in query

    @pytest.mark.asyncio
    async def test_reset_indexing_status_live_only_leaves_the_trash(self, neo4j_provider: Neo4jProvider) -> None:
        from app.services.graph_db.common.record_visibility import RecordVisibility

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.reset_indexing_status_for_connector(
            "app-1", "AUTO_INDEX_OFF", only_statuses=["QUEUED"], visibility=RecordVisibility.LIVE
        )
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "(n.isDeleted IS NULL OR n.isDeleted = false OR NOT n.isDeleted IN [true, false])" in query

    @pytest.mark.asyncio
    async def test_get_documents_paginated_after_key(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.get_documents_paginated(
            "records", limit=2, filters={"reason": "off"}, sort_field="_key", after_key="k1"
        )
        query = neo4j_provider.client.execute_query.await_args.args[0]
        params = neo4j_provider.client.execute_query.await_args.kwargs["parameters"]
        assert "n.id > $after_key" in query
        # The filtered fields lead, so a (filters..., id) composite index
        # serves the order; equality filters leave it the same order.
        assert "ORDER BY n.reason, n.id ASC" in query
        assert params["after_key"] == "k1"

    @pytest.mark.asyncio
    async def test_get_documents_paginated_after_key_needs_key_order(self, neo4j_provider: Neo4jProvider) -> None:
        with pytest.raises(ValueError):
            await neo4j_provider.get_documents_paginated("records", after_key="k1")

    @pytest.mark.asyncio
    async def test_reset_indexing_status_with_an_empty_status_list_writes_nothing(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.reset_indexing_status_for_connector(
            "app-1", "AUTO_INDEX_OFF", only_statuses=[]
        )
        neo4j_provider.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_departments_with_and_without_org(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"d.departmentName": "Engineering"}, {"d.departmentName": "HR"}]
        )

        with_org = await neo4j_provider.get_departments("org-1", transaction="txn-dept")
        without_org = await neo4j_provider.get_departments()

        assert with_org == ["Engineering", "HR"]
        assert without_org == ["Engineering", "HR"]

    @pytest.mark.asyncio
    async def test_get_departments_returns_empty_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("dept fail"))

        result = await neo4j_provider.get_departments("org-1")

        assert result == []

    @pytest.mark.asyncio
    async def test_logs_warning_when_orphan_cleanup_partial(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"kid_list": ["k1", "k2"], "rel_count": 2}],  # step 1
                [{"deleted_count": 1}],  # step 2 knowledge deleted only one -> warn
                [],  # steps 3-7: no toolset
                [{"sid_list": [], "rel_count": 0}],  # step 7b: no MCP server
                [{"deleted_count": 1}],  # step 8
            ]
        )

        result = await neo4j_provider.hard_delete_agent("agent-1")

        assert neo4j_provider.logger.warning.called
        assert result["agents_deleted"] == 1      # the cleanup went on to delete the agent

    @pytest.mark.asyncio
    async def test_returns_zero_counts_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("db fail"))

        result = await neo4j_provider.hard_delete_agent("agent-1")

        assert result == {
            "agents_deleted": 0,
            "toolsets_deleted": 0,
            "tools_deleted": 0,
            "knowledge_deleted": 0,
            "edges_deleted": 0,
            "mcp_servers_deleted": 0,
        }

    @pytest.mark.asyncio
    async def test_returns_false_when_no_permission(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_document = AsyncMock(return_value={"_key": "a1"})  # type: ignore[method-assign]
        neo4j_provider.check_agent_permission = AsyncMock(return_value=None)  # type: ignore[method-assign]

        result = await neo4j_provider.delete_agent("a1", "u1", "o1")

        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_when_user_cannot_delete(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_document = AsyncMock(return_value={"_key": "a1"})  # type: ignore[method-assign]
        neo4j_provider.check_agent_permission = AsyncMock(  # type: ignore[method-assign]
            return_value={"can_delete": False}
        )

        result = await neo4j_provider.delete_agent("a1", "u1", "o1")

        assert result is False

    @pytest.mark.asyncio
    async def test_soft_delete_success_calls_update_node(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_document = AsyncMock(return_value={"_key": "a1"})  # type: ignore[method-assign]
        neo4j_provider.check_agent_permission = AsyncMock(  # type: ignore[method-assign]
            return_value={"can_delete": True}
        )
        neo4j_provider.update_node = AsyncMock(return_value=True)  # type: ignore[method-assign]

        with patch(
            "app.services.graph_db.neo4j.neo4j_provider.get_epoch_timestamp_in_ms",
            return_value=987654321,
        ):
            result = await neo4j_provider.delete_agent("a1", "u1", "o1", transaction="txn-del")

        assert result is True
        neo4j_provider.update_node.assert_awaited_once()
        args, kwargs = neo4j_provider.update_node.await_args
        assert args[0] == "a1"
        assert args[1] == "agentInstances"
        payload = args[2]
        assert payload["isDeleted"] is True
        assert payload["deletedAtTimestamp"] == 987654321
        assert payload["deletedByUserId"] == "u1"
        assert kwargs["transaction"] == "txn-del"

    @pytest.mark.asyncio
    async def test_returns_false_when_soft_delete_update_fails(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_document = AsyncMock(return_value={"_key": "a1"})  # type: ignore[method-assign]
        neo4j_provider.check_agent_permission = AsyncMock(  # type: ignore[method-assign]
            return_value={"can_delete": True}
        )
        neo4j_provider.update_node = AsyncMock(return_value=False)  # type: ignore[method-assign]

        result = await neo4j_provider.delete_agent("a1", "u1", "o1")

        assert result is False

    @pytest.mark.asyncio
    async def test_returns_false_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_document = AsyncMock(side_effect=RuntimeError("db fail"))  # type: ignore[method-assign]

        result = await neo4j_provider.delete_agent("a1", "u1", "o1")

        assert result is False
        # delete_agent exits early when get_document raises
        assert neo4j_provider.client.execute_query.await_count == 0

    @pytest.mark.asyncio
    async def test_paging_uses_non_negative_start_index(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [
                    {"agent": {"id": "a1", "name": "A", "updatedAtTimestamp": 1}, "role": "OWNER", "access_type": "INDIVIDUAL", "priority": 1}
                ],
                [{"org_shared_ids": []}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda data, _collection: {"_key": data["id"], "name": data["name"], "updatedAtTimestamp": data.get("updatedAtTimestamp")}
        )
        neo4j_provider._project_agents_toolsets_and_knowledge = AsyncMock(return_value={"a1": {"toolsets": [], "knowledge": []}})  # type: ignore[method-assign]
        neo4j_provider._project_agents_mcp_servers = AsyncMock(return_value={})  # type: ignore[method-assign]

        result = await neo4j_provider.get_all_agents("user-1", "org-1", page=0, limit=10)

        assert isinstance(result, dict)
        assert result["totalItems"] == 1
        assert len(result["agents"]) == 1

    @pytest.mark.asyncio
    async def test_returns_empty_list_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("db fail"))

        result = await neo4j_provider.get_all_agents("user-1", "org-1")

        assert result == []

    @pytest.mark.asyncio
    async def test_web_search_agents_dedupe_rows_by_agent_key(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {"name": "A", "_key": "a1", "creatorName": "Alice"},
                {"name": "A duplicate", "_key": "a1", "creatorName": "Alice"},
                {"name": "B", "_key": "a2", "creatorName": None},
            ]
        )

        result = await neo4j_provider.get_agents_by_web_search_provider("org-1", "serper")

        assert result == [
            {"name": "A", "_key": "a1", "creatorName": "Alice"},
            {"name": "B", "_key": "a2", "creatorName": None},
        ]

    @pytest.mark.asyncio
    async def test_web_search_agents_skip_rows_without_key(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {"name": "NoKeyA", "creatorName": "Alice"},
                {"name": "WithKey", "_key": "a2", "creatorName": "Bob"},
                {"name": "NoKeyB", "_key": None, "creatorName": "Chris"},
            ]
        )

        result = await neo4j_provider.get_agents_by_web_search_provider("org-1", "serper")

        assert result == [{"name": "WithKey", "_key": "a2", "creatorName": "Bob"}]

    @pytest.mark.asyncio
    async def test_passes_org_and_provider_parameters(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider.get_agents_by_web_search_provider("org-9", "tavily")

        neo4j_provider.client.execute_query.assert_awaited_once()
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"org_id": "org-9", "provider": "tavily"}

    @pytest.mark.asyncio
    async def test_web_search_agents_raise_on_query_error(self, neo4j_provider: Neo4jProvider):
        # a delete is refused on this answer: a failed read must never read as no agents
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("query failed"))

        with pytest.raises(RuntimeError, match="query failed"):
            await neo4j_provider.get_agents_by_web_search_provider("org-1", "serper")

    @pytest.mark.asyncio
    async def test_dedupes_rows_by_agent_key(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {"name": "A", "_key": "a1", "creatorName": "Alice"},
                {"name": "A duplicate", "_key": "a1", "creatorName": "Alice"},
                {"name": "B", "_key": "a2", "creatorName": None},
            ]
        )

        result = await neo4j_provider.get_agents_by_model_key("org-1", "model-key-1")

        assert result == [
            {"name": "A", "_key": "a1", "creatorName": "Alice"},
            {"name": "B", "_key": "a2", "creatorName": None},
        ]

    @pytest.mark.asyncio
    async def test_skips_rows_without_key(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {"name": "NoKeyA", "creatorName": "Alice"},
                {"name": "WithKey", "_key": "a2", "creatorName": "Bob"},
                {"name": "NoKeyB", "_key": None, "creatorName": "Chris"},
            ]
        )

        result = await neo4j_provider.get_agents_by_model_key("org-1", "model-key-1")

        assert result == [{"name": "WithKey", "_key": "a2", "creatorName": "Bob"}]

    @pytest.mark.asyncio
    async def test_keeps_first_row_when_duplicate_key_has_conflicting_payload(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {"name": "Original", "_key": "a1", "creatorName": "Alice"},
                {"name": "Mutated", "_key": "a1", "creatorName": "Mallory"},
                {"name": "Other", "_key": "a2", "creatorName": "Bob"},
            ]
        )

        result = await neo4j_provider.get_agents_by_model_key("org-1", "model-key-1")

        assert result == [
            {"name": "Original", "_key": "a1", "creatorName": "Alice"},
            {"name": "Other", "_key": "a2", "creatorName": "Bob"},
        ]

    @pytest.mark.asyncio
    async def test_passes_org_and_model_parameters(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider.get_agents_by_model_key("org-9", "model-x")

        neo4j_provider.client.execute_query.assert_awaited_once()
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"org_id": "org-9", "model_key": "model-x"}

    @pytest.mark.asyncio
    async def test_raises_on_query_error(self, neo4j_provider: Neo4jProvider):
        # a delete is refused on this answer: a failed read must never read as no agents
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("query failed"))

        with pytest.raises(RuntimeError, match="query failed"):
            await neo4j_provider.get_agents_by_model_key("org-1", "model-key-1")


class TestDuplicateAndSyncOperations:
    @pytest.mark.asyncio
    async def test_find_duplicate_records_with_optional_filters(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"r": {"id": "rec-2"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            return_value={"_key": "rec-2", "id": "rec-2"}
        )

        result = await neo4j_provider.find_duplicate_records(
            "rec-1",
            "md5-1",
            org_id="org-9",
            record_type="FILE",
            size_in_bytes=42,
            transaction="txn-dup",
        )

        assert result == [{"_key": "rec-2", "id": "rec-2"}]
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {
            "md5_checksum": "md5-1",
            "record_key": "rec-1",
            "org_id": "org-9",
            "record_type": "FILE",
            "size_in_bytes": 42,
        }
        assert kwargs["txn_id"] == "txn-dup"

    @pytest.mark.asyncio
    async def test_find_duplicate_records_returns_empty_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("dup fail"))
        assert await neo4j_provider.find_duplicate_records("rec-1", "md5-1", org_id="org-9") == []

    @pytest.mark.asyncio
    async def test_find_duplicate_records_org_id_scoping(self, neo4j_provider: Neo4jProvider):
        """org_id is always passed as a query parameter, restricting dedup
        matches to within-org."""
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={})  # type: ignore[method-assign]

        await neo4j_provider.find_duplicate_records("rec-1", "md5-1", org_id="org-9")

        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"]["org_id"] == "org-9"

    @pytest.mark.asyncio
    async def test_find_next_queued_duplicate_returns_none_when_reference_not_found(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.find_next_queued_duplicate("rec-1") is None
        assert neo4j_provider.client.execute_query.await_count == 1

    @pytest.mark.asyncio
    async def test_find_next_queued_duplicate_returns_none_without_md5(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"record": {"id": "rec-1"}}])
        assert await neo4j_provider.find_next_queued_duplicate("rec-1") is None
        assert neo4j_provider.client.execute_query.await_count == 1

    @pytest.mark.asyncio
    async def test_find_next_queued_duplicate_success(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"record": {"id": "rec-1", "md5Checksum": "m1", "sizeInBytes": 10, "orgId": "org-1"}}],
                [{"record": {"id": "rec-2"}}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "rec-2"})  # type: ignore[method-assign]

        found = await neo4j_provider.find_next_queued_duplicate("rec-1", transaction="txn-q")

        assert found == {"_key": "rec-2"}
        second_call = neo4j_provider.client.execute_query.await_args_list[1].kwargs
        assert second_call["parameters"]["queued_status"] == "QUEUED"
        assert second_call["parameters"]["size_in_bytes"] == 10
        assert second_call["parameters"]["org_id"] == "org-1"
        assert second_call["txn_id"] == "txn-q"

    @pytest.mark.asyncio
    async def test_get_taxonomy_entities_for_record_without_a_client_raises(self, neo4j_provider: Neo4jProvider):
        """[] would sync a duplicate's points without its taxonomy and log nothing."""
        neo4j_provider.client = None
        with pytest.raises(RuntimeError):
            await neo4j_provider.get_taxonomy_entities_for_record("rec-1")

    @pytest.mark.asyncio
    async def test_find_next_queued_duplicate_needs_an_org(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"record": {"id": "rec-1", "md5Checksum": "m1"}}]
        )

        assert await neo4j_provider.find_next_queued_duplicate("rec-1") is None
        assert neo4j_provider.client.execute_query.await_count == 1

    @pytest.mark.asyncio
    async def test_find_next_queued_duplicate_scopes_to_reference_records_org(
        self, neo4j_provider: Neo4jProvider
    ):
        """The queued-duplicate search must never cross into another org —
        scoped internally from the reference record's own orgId, so no
        caller can omit it."""
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"record": {"id": "rec-1", "md5Checksum": "m1", "orgId": "org-9"}}],
                [{"record": {"id": "rec-2"}}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "rec-2"})  # type: ignore[method-assign]

        await neo4j_provider.find_next_queued_duplicate("rec-1")

        second_call = neo4j_provider.client.execute_query.await_args_list[1].kwargs
        assert second_call["parameters"]["org_id"] == "org-9"

    @pytest.mark.asyncio
    async def test_update_queued_duplicates_status_returns_zero_on_missing_reference(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.update_queued_duplicates_status("rec-1", "COMPLETED", run_md5="m1") == 0

    @pytest.mark.asyncio
    async def test_update_queued_duplicates_status_without_org_promotes_nothing(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"record": {"id": "rec-1", "md5Checksum": "m1"}}]
        )
        assert await neo4j_provider.update_queued_duplicates_status("rec-1", "COMPLETED", run_md5="m1") == 0
        assert neo4j_provider.client.execute_query.await_count == 1

    @pytest.mark.asyncio
    async def test_update_queued_duplicates_status_is_scoped_to_reference_org(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[[{"record": {"id": "rec-1", "orgId": "org-1", "md5Checksum": "m1", "extractionStatus": "COMPLETED"}}], []]
        )
        await neo4j_provider.update_queued_duplicates_status("rec-1", "COMPLETED", run_md5="m1")
        call = neo4j_provider.client.execute_query.await_args_list[1]
        assert "record.orgId = $org_id" in call.args[0]
        assert call.kwargs["parameters"]["org_id"] == "org-1"

    @pytest.mark.asyncio
    async def test_update_queued_duplicates_status_updates_records_and_maps_completed_status(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"record": {"id": "rec-1", "orgId": "org-1", "md5Checksum": "m1", "sizeInBytes": 12, "extractionStatus": "COMPLETED"}}],
                [{"record": {"id": "rec-2"}}, {"record": {"id": "rec-3"}}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=[{"_key": "rec-2"}, {"_key": "rec-3"}]
        )
        neo4j_provider.batch_update_nodes = AsyncMock(return_value=True)  # type: ignore[method-assign]
        neo4j_provider._promote_queued_copies = AsyncMock(side_effect=lambda updates, txn=None, promoted_ids=None: len(updates))  # type: ignore[method-assign]

        with patch("app.services.graph_db.neo4j.neo4j_provider.get_epoch_timestamp_in_ms", return_value=101):
            updated_count = await neo4j_provider.update_queued_duplicates_status(
                "rec-1",
                "COMPLETED",
                virtual_record_id="v-1",
                transaction="txn-upd",
                run_md5="m1",
            )

        assert updated_count == 2
        # The primary's reconcile flag is written first, in a batch of its own (a crash between the two writes leaves a marker
        # that finds no copies, never copies promoted with nothing to trigger their taxonomy). Re-armed with a fresh due time
        # and attempt count, so a record that gave up before gets the full retry budget again.
        flag = neo4j_provider.batch_update_nodes.await_args.args[0]
        assert flag == [{
            "id": "rec-1", "duplicateReconcilePending": True,
            "duplicateReconcileAttempts": 0, "duplicateReconcileToken": 1, "duplicateReconcileDueAt": 101 + DUPLICATE_RECONCILE_GRACE_MS,
        }]
        assert neo4j_provider.batch_update_nodes.await_args.args[1] == "records"
        assert neo4j_provider.batch_update_nodes.await_args.args[2] == "txn-upd"
        payload = neo4j_provider._promote_queued_copies.await_args.args[0]
        assert len(payload) == 2
        assert payload[0]["indexingStatus"] == "COMPLETED"
        # Searchable at once: the copy owes its enrichment, in the same write as its status.
        assert payload[0]["extractionStatus"] == "NOT_STARTED"
        assert payload[0]["classifyOwed"] is True
        assert payload[0]["classifyOwedDueAt"] == 101 + DUPLICATE_RECONCILE_GRACE_MS
        assert "entitiesOwed" not in payload[0]
        assert payload[0]["virtualRecordId"] == "v-1"
        assert payload[1]["lastIndexTimestamp"] == 101
        assert neo4j_provider._promote_queued_copies.await_args.args[1] == "txn-upd"

    @pytest.mark.asyncio
    async def test_update_queued_duplicates_status_gives_promoted_ids_the_copies_the_write_changed(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"record": {"id": "rec-1", "orgId": "org-1", "md5Checksum": "m1", "extractionStatus": "COMPLETED"}}],
                [{"record": {"id": "rec-2"}}, {"record": {"id": "rec-3"}}],
                # The ids the promotion wrote: rec-3 had a reindex request meanwhile.
                [{"id": "rec-2"}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=[{"_key": "rec-2"}, {"_key": "rec-3"}]
        )
        neo4j_provider.batch_update_nodes = AsyncMock(return_value=True)  # type: ignore[method-assign]
        promoted = ["earlier"]

        updated = await neo4j_provider.update_queued_duplicates_status("rec-1", "COMPLETED", "v-1", promoted_ids=promoted, run_md5="m1")

        assert updated == 1 and promoted == ["earlier", "rec-2"]

    @pytest.mark.asyncio
    async def test_update_queued_duplicates_status_maps_failed_and_empty(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"record": {"id": "rec-1", "orgId": "org-1", "md5Checksum": "m1"}}],
                [{"record": {"id": "rec-2"}}],
                [{"record": {"id": "rec-1", "orgId": "org-1", "md5Checksum": "m1"}}],
                [{"record": {"id": "rec-2"}}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "rec-2"})  # type: ignore[method-assign]
        neo4j_provider.batch_update_nodes = AsyncMock(return_value=True)  # type: ignore[method-assign]
        neo4j_provider._promote_queued_copies = AsyncMock(side_effect=lambda updates, txn=None, promoted_ids=None: len(updates))  # type: ignore[method-assign]

        await neo4j_provider.update_queued_duplicates_status("rec-1", "FAILED", run_md5="m1")
        failed_payload = neo4j_provider._promote_queued_copies.await_args_list[0].args[0]
        assert failed_payload[0]["extractionStatus"] == "FAILED"
        # A failed primary has no taxonomy to copy (KG-51): no flag batch at all.
        neo4j_provider.batch_update_nodes.assert_not_awaited()

        await neo4j_provider.update_queued_duplicates_status("rec-1", "EMPTY", run_md5="m1")
        empty_payload = neo4j_provider._promote_queued_copies.await_args_list[1].args[0]
        assert empty_payload[0]["extractionStatus"] == "EMPTY"
        assert neo4j_provider.batch_update_nodes.await_args.args[0][0]["duplicateReconcilePending"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("primary_extraction", ["QUEUED", "IN_PROGRESS", "PAUSED"])
    async def test_queued_duplicates_do_not_wait_for_the_primarys_enrichment(
        self, neo4j_provider: Neo4jProvider, primary_extraction: str
    ) -> None:
        primary = {"id": "rec-1", "orgId": "org-1", "md5Checksum": "m1", "extractionStatus": primary_extraction}
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[[{"record": primary}], [{"record": {"id": "rec-2"}}]])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "rec-2"})  # type: ignore[method-assign]
        neo4j_provider.batch_update_nodes = AsyncMock(return_value=True)  # type: ignore[method-assign]
        neo4j_provider._promote_queued_copies = AsyncMock(side_effect=lambda updates, txn=None, promoted_ids=None: len(updates))  # type: ignore[method-assign]

        assert await neo4j_provider.update_queued_duplicates_status(
            "rec-1", "COMPLETED", virtual_record_id="v-1", entities_owed=True,
            run_md5="m1",
        ) == 1

        written = neo4j_provider._promote_queued_copies.await_args.args[0][0]
        assert written["extractionStatus"] == "NOT_STARTED", "never the twin's in-flight value (#3878)"
        assert written["classifyOwed"] is True and written["entitiesOwed"] is True

    @pytest.mark.asyncio
    async def test_a_primary_from_before_the_status_was_written_still_promotes(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        primary = {"id": "rec-1", "orgId": "org-1", "md5Checksum": "m1"}
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[[{"record": primary}], [{"record": {"id": "rec-2"}}]])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "rec-2"})  # type: ignore[method-assign]
        neo4j_provider.batch_update_nodes = AsyncMock(return_value=True)  # type: ignore[method-assign]
        neo4j_provider._promote_queued_copies = AsyncMock(side_effect=lambda updates, txn=None, promoted_ids=None: len(updates))  # type: ignore[method-assign]

        assert await neo4j_provider.update_queued_duplicates_status("rec-1", "COMPLETED", virtual_record_id="v-1", run_md5="m1") == 1

        assert neo4j_provider._promote_queued_copies.await_args.args[0][0]["extractionStatus"] == "COMPLETED"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("primary_extraction", ["FAILED", "COMPLETED", "NOT_STARTED"])
    async def test_promoted_duplicates_owe_their_enrichment_whatever_the_primarys_outcome(
        self, neo4j_provider: Neo4jProvider, primary_extraction: str
    ) -> None:
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"record": {"id": "rec-1", "orgId": "org-1", "md5Checksum": "m1", "extractionStatus": primary_extraction}}],
                [{"record": {"id": "rec-2"}}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "rec-2"})  # type: ignore[method-assign]
        neo4j_provider.batch_update_nodes = AsyncMock(return_value=True)  # type: ignore[method-assign]
        neo4j_provider._promote_queued_copies = AsyncMock(side_effect=lambda updates, txn=None, promoted_ids=None: len(updates))  # type: ignore[method-assign]

        await neo4j_provider.update_queued_duplicates_status("rec-1", "COMPLETED", virtual_record_id="v-1", run_md5="m1")

        written = neo4j_provider._promote_queued_copies.await_args.args[0][0]
        assert written["extractionStatus"] == "NOT_STARTED" and written["classifyOwed"] is True

    @pytest.mark.asyncio
    async def test_update_queued_duplicates_status_includes_reason(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"record": {"id": "rec-1", "orgId": "org-1", "md5Checksum": "m1"}}],
                [{"record": {"id": "rec-2"}}],
            ]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "rec-2"})  # type: ignore[method-assign]
        neo4j_provider.batch_update_nodes = AsyncMock(return_value=True)  # type: ignore[method-assign]
        neo4j_provider._promote_queued_copies = AsyncMock(side_effect=lambda updates, txn=None, promoted_ids=None: len(updates))  # type: ignore[method-assign]

        await neo4j_provider.update_queued_duplicates_status(
            "rec-1",
            "FAILED",
            reason="Primary duplicate indexing failed: Rate limit exceeded",
            run_md5="m1",
        )

        payload = neo4j_provider._promote_queued_copies.await_args.args[0]
        assert payload[0]["reason"] == "Primary duplicate indexing failed: Rate limit exceeded"

    @pytest.mark.asyncio
    async def test_update_queued_duplicates_status_returns_minus_one_on_exception(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("queue fail"))
        assert await neo4j_provider.update_queued_duplicates_status("rec-1", "COMPLETED", run_md5="m1") == -1

    @pytest.mark.asyncio
    async def test_copy_document_relationships_copies_expected_edge_types(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"target_id": "d1"}],  # department
                [{"target_id": "c1"}],  # category
                [],  # language
                [{"target_id": "t1"}],  # topic
            ]
        )
        neo4j_provider.batch_create_edges = AsyncMock()  # type: ignore[method-assign]

        with patch("app.services.graph_db.neo4j.neo4j_provider.get_epoch_timestamp_in_ms", return_value=111):
            ok = await neo4j_provider.copy_document_relationships("src-1", "dst-1", transaction="txn-copy")

        assert ok is True
        assert neo4j_provider.batch_create_edges.await_count == 3
        first_edges = neo4j_provider.batch_create_edges.await_args_list[0].args[0]
        assert first_edges[0]["to_collection"] == "departments"
        assert first_edges[0]["from_id"] == "dst-1"
        assert first_edges[0]["createdAtTimestamp"] == 111
        second_rel = neo4j_provider.batch_create_edges.await_args_list[1].args[1]
        assert second_rel == "BELONGS_TO_CATEGORY"
        last_rel = neo4j_provider.batch_create_edges.await_args_list[2].args[1]
        assert last_rel == "BELONGS_TO_TOPIC"

    @pytest.mark.asyncio
    async def test_copy_document_relationships_returns_false_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("copy fail"))
        assert await neo4j_provider.copy_document_relationships("src-1", "dst-1") is False

    @pytest.mark.asyncio
    async def test_copy_document_relationships_preserves_subcategory_label(
        self, neo4j_provider: Neo4jProvider
    ):
        """A BELONGS_TO_CATEGORY edge pointing at a Subcategory1 node must be
        copied into the subcategories1 collection, not silently promoted to
        'categories' -- batch_create_edges MATCHes on the label, so getting
        this wrong makes the MATCH miss the real node and silently drop the
        edge (the regression this fixes).
        """
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [],  # department
                [{"target_id": "sub-1", "target_labels": ["Subcategories1"]}],  # category
                [],  # language
                [],  # topic
            ]
        )
        neo4j_provider.batch_create_edges = AsyncMock()  # type: ignore[method-assign]

        ok = await neo4j_provider.copy_document_relationships("src-1", "dst-1")

        assert ok is True
        neo4j_provider.batch_create_edges.assert_awaited_once()
        edges = neo4j_provider.batch_create_edges.await_args.args[0]
        assert edges[0]["to_id"] == "sub-1"
        assert edges[0]["to_collection"] == "subcategories1"

    @pytest.mark.asyncio
    async def test_copy_document_relationships_deeper_subcategory_level(
        self, neo4j_provider: Neo4jProvider
    ):
        """Same regression, one level deeper: Subcategory3 must resolve to
        subcategories3, not categories or subcategories1."""
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [],  # department
                [{"target_id": "sub-3", "target_labels": ["Subcategories3"]}],  # category
                [],  # language
                [],  # topic
            ]
        )
        neo4j_provider.batch_create_edges = AsyncMock()  # type: ignore[method-assign]

        ok = await neo4j_provider.copy_document_relationships("src-1", "dst-1")

        assert ok is True
        edges = neo4j_provider.batch_create_edges.await_args.args[0]
        assert edges[0]["to_collection"] == "subcategories3"

    @pytest.mark.asyncio
    async def test_copy_document_relationships_unrecognised_label_falls_back(
        self, neo4j_provider: Neo4jProvider
    ):
        """An unrecognised label must not drop the edge outright -- it falls
        back to the group's first collection rather than raising."""
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [],  # department
                [{"target_id": "c-mystery", "target_labels": ["SomeUnknownLabel"]}],  # category
                [],  # language
                [],  # topic
            ]
        )
        neo4j_provider.batch_create_edges = AsyncMock()  # type: ignore[method-assign]

        ok = await neo4j_provider.copy_document_relationships("src-1", "dst-1")

        assert ok is True
        edges = neo4j_provider.batch_create_edges.await_args.args[0]
        assert edges[0]["to_collection"] == "categories"

    @pytest.mark.asyncio
    async def test_get_taxonomy_entities_for_record_empty_key_returns_empty(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock()
        result = await neo4j_provider.get_taxonomy_entities_for_record("")
        assert result == []
        neo4j_provider.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_taxonomy_entities_for_record_resolves_subcategory_level(
        self, neo4j_provider: Neo4jProvider
    ):
        """A Subcategory1-labelled node under BELONGS_TO_CATEGORY must resolve
        to entityType=subcategory, mirroring the edge-copy fix above."""
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [
                    {"entityId": "cat-1", "name": "Finance", "nodeLabels": ["Categories"]},
                    {"entityId": "sub-1", "name": "Budgets", "nodeLabels": ["Subcategories1"]},
                ],  # category_group
                [{"entityId": "dept-1", "name": "Engineering", "nodeLabels": ["Departments"]}],
                [{"entityId": "topic-1", "name": "OKRs", "nodeLabels": ["Topics"]}],
                [{"entityId": "lang-1", "name": "English", "nodeLabels": ["Languages"]}],
            ]
        )

        result = await neo4j_provider.get_taxonomy_entities_for_record("rec-1")

        by_id = {row["entityId"]: row for row in result}
        assert by_id["cat-1"]["entityType"] == "category"
        assert by_id["sub-1"]["entityType"] == "subcategory"
        assert by_id["dept-1"]["entityType"] == "department"
        assert by_id["topic-1"]["entityType"] == "topic"
        assert by_id["lang-1"]["entityType"] == "language"
        assert all("nodeLabels" not in row for row in result)

    @pytest.mark.asyncio
    async def test_get_taxonomy_entities_for_record_group_failure_raises(
        self, neo4j_provider: Neo4jProvider
    ):
        """A partial result would read as the record having fewer entities."""
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                RuntimeError("category query failed"),
                [{"entityId": "dept-1", "name": "Engineering", "nodeLabels": ["Departments"]}],
                [],
                [],
            ]
        )

        with pytest.raises(RuntimeError, match="category query failed"):
            await neo4j_provider.get_taxonomy_entities_for_record("rec-1")

    @pytest.mark.asyncio
    async def test_get_user_apps_success_and_error(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"app": {"id": "app-1"}}, {"app": None}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "app-1"})  # type: ignore[method-assign]
        apps = await neo4j_provider.get_user_apps("user-1", transaction="txn-apps")
        assert apps == [{"_key": "app-1"}]

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("apps fail"))
        with pytest.raises(RuntimeError):
            await neo4j_provider.get_user_apps("user-1")

    @pytest.mark.asyncio
    async def test_get_user_app_ids_filters_missing_ids(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_apps = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"id": "a1"}, {"_key": "a2"}, None, {}, {"id": None, "_key": None}]
        )
        assert await neo4j_provider._get_user_app_ids("user-1") == ["a1", "a2"]

    @pytest.mark.asyncio
    async def test_get_user_app_ids_gates_by_the_request_org(self, neo4j_provider: Neo4jProvider):
        """Not the org on the user node, which another org's sign-up can overwrite."""
        neo4j_provider.get_gated_apps = AsyncMock(return_value=[{"id": "a1"}])  # type: ignore[method-assign]
        neo4j_provider.get_user_apps = AsyncMock()  # type: ignore[method-assign]
        assert await neo4j_provider._get_user_app_ids("user-1", "org-1") == ["a1"]
        neo4j_provider.get_gated_apps.assert_awaited_once_with("user-1", "org-1")
        neo4j_provider.get_user_apps.assert_not_called()

    @pytest.mark.asyncio
    async def test_sync_point_get_upsert_and_remove(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"sp": {"syncPointKey": "k1"}}])
        neo4j_provider._neo4j_to_arango_node = MagicMock(return_value={"_key": "k1"})  # type: ignore[method-assign]
        found = await neo4j_provider.get_sync_point("k1", "syncPoints", transaction="txn-sp")
        assert found == {"_key": "k1"}

        # One MERGE: createdAtTimestamp only on create, updatedAtTimestamp on every write.
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        with patch("app.services.graph_db.neo4j.neo4j_provider.get_epoch_timestamp_in_ms", return_value=200):
            upserted = await neo4j_provider.upsert_sync_point("k1", {"cursor": "c1"}, "syncPoints")
        assert upserted is True
        query, parameters = neo4j_provider.client.execute_query.await_args.args[:2]
        assert "MERGE" in query and "ON CREATE SET sp.createdAtTimestamp = $now" in query
        assert parameters["key"] == "k1" and parameters["now"] == 200
        assert "createdAtTimestamp" not in parameters["data"]
        assert parameters["data"]["updatedAtTimestamp"] == 200

        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.remove_sync_point("k1", "syncPoints", transaction="txn-rm")
        rm_kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert rm_kwargs["parameters"] == {"key": "k1"}
        assert rm_kwargs["txn_id"] == "txn-rm"

    @pytest.mark.asyncio
    async def test_sync_point_methods_error_paths(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("sync fail"))
        assert await neo4j_provider.get_sync_point("k1", "syncPoints") is None

        neo4j_provider.get_sync_point = AsyncMock(return_value=None)  # type: ignore[method-assign]
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("upsert fail"))
        with pytest.raises(RuntimeError):
            await neo4j_provider.upsert_sync_point("k1", {"cursor": "c1"}, "syncPoints")

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("remove fail"))
        with pytest.raises(RuntimeError):
            await neo4j_provider.remove_sync_point("k1", "syncPoints")

    @pytest.mark.asyncio
    async def test_upsert_does_not_create_a_second_sync_point_when_its_read_fails(
        self, neo4j_provider: Neo4jProvider
    ):
        """No read decides insert-or-update any more: the upsert is one MERGE
        on syncPointKey, so a failing graph raises and nothing else is written."""
        queries: list[str] = []

        async def graph_flapping(query, *_args, **_kwargs):
            queries.append(query)
            raise RuntimeError("graph is restarting")

        neo4j_provider.client.execute_query = AsyncMock(side_effect=graph_flapping)

        with pytest.raises(RuntimeError):
            await neo4j_provider.upsert_sync_point("k1", {"cursor": "c1"}, "syncPoints")

        assert len(queries) == 1 and "MERGE" in queries[0], queries


class TestVirtualAccessAndRecordLookup:
    @pytest.mark.asyncio
    async def test_get_virtual_ids_for_connector_dedupes_and_passes_metadata(
        self, neo4j_provider: Neo4jProvider
    ):
        walk = WalkClient([["v1", "r1"], ["v1", "r1-mutated"], ["v2", "r2"], [None, "rx"]])
        neo4j_provider.client.execute_query = walk.execute_query

        result = await neo4j_provider._get_virtual_ids_for_connector(
            "user-1",
            "org-1",
            "conn-1",
            metadata_filters={
                "departments": ["Engineering"],
                "languages": ["English"],
                "topics": ["AI"],
            },
        )

        assert result == {"v1": "r1", "v2": "r2"}
        for query, parameters, kwargs in walk.calls:
            assert kwargs["plain"] is True
            if query.startswith("SHOW SETTINGS") or "queryJmx" in query:  # the page bound and the start time are the server's own
                continue
            assert parameters["userId"] == "user-1"
            assert parameters["orgId"] == "org-1"
            assert parameters["connectorId"] == "conn-1"
            if "AS seeds" in query:  # the seed read filters on nothing of the search, so its plan serves every search
                assert "departmentNames" not in parameters
                continue
            assert parameters["departmentNames"] == ["Engineering"]
            assert parameters["languageNames"] == ["English"]
            assert parameters["topicNames"] == ["AI"]

    @pytest.mark.asyncio
    async def test_get_virtual_ids_for_connector_follows_a_role_to_a_record(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        # BookStack shares a page with a role as Role -> Record. The real-graph check
        # is tests/integration/graph_db/test_connector_search_access.py.
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-1")

        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "(userDoc)-[:PERMISSION]->(g:Group)-[:PERMISSION]->" not in query
        assert "(userDoc)-[:PERMISSION]->(g)-[:PERMISSION]->(granted)" in query
        # the principal must be a team, group or role of the request's org (the shared org-scope fragment)
        from app.services.graph_db.common.org_scope import cypher_principal_of_org
        assert cypher_principal_of_org("g", "$orgId") in query

    @pytest.mark.asyncio
    async def test_get_virtual_ids_for_connector_returns_empty_on_exception(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("connector fail"))
        assert await neo4j_provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-1") == {}

    @pytest.mark.asyncio
    async def test_get_kb_virtual_ids_with_kb_filter_and_metadata(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"pairs": [["v1", "r1"], ["v1", "r1-later"], ["v2", "r2"]]}]
        )

        result = await neo4j_provider._get_kb_virtual_ids(
            "user-1",
            "org-1",
            kb_ids=["kb-1", "kb-2"],
            metadata_filters={"categories": ["Policy"]},
        )

        assert result == {"v1": "r1", "v2": "r2"}
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"]["kb_ids"] == ["kb-1", "kb-2"]
        assert kwargs["parameters"]["categoryNames"] == ["Policy"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method, args", [
        ("_get_kb_virtual_ids_for_kb", ("kb-1",)),
    ])
    async def test_whole_scope_virtual_id_maps_read_one_row(
        self, neo4j_provider: Neo4jProvider, method: str, args: tuple
    ) -> None:
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"pairs": [["v1", "r1"], ["v1", "r1-later"], ["v2", "r2"], ["v3", None]]}]
        )

        assert await getattr(neo4j_provider, method)(*args) == {"v1": "r1", "v2": "r2"}
        call = neo4j_provider.client.execute_query.await_args
        assert call.kwargs["plain"] is True
        assert "RETURN collect([virtualId, recordId]) AS pairs" in call.args[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("rows", [[], [{"pairs": []}], [{"pairs": None}]])
    async def test_virtual_id_maps_empty_result(self, neo4j_provider: Neo4jProvider, rows: list) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=rows)
        assert await neo4j_provider._get_virtual_ids_for_connector("user-1", "org-1", "conn-1") == {}
        assert await neo4j_provider._get_kb_virtual_ids("user-1", "org-1") == {}

    @pytest.mark.asyncio
    async def test_get_kb_virtual_ids_returns_empty_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("kb fail"))
        assert await neo4j_provider._get_kb_virtual_ids("user-1", "org-1") == {}

    @pytest.mark.asyncio
    async def test_get_kb_virtual_ids_excludes_hidden_when_unfiltered(
        self, neo4j_provider: Neo4jProvider
    ):
        """The 'all accessible KBs' scenario (no kb_ids) must never surface a
        hidden KB (e.g. a project's linked file collection)."""
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider._get_kb_virtual_ids("user-1", "org-1", kb_ids=None)

        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert query.count("coalesce(kb.isHidden, false) = false") == 2

    @pytest.mark.asyncio
    async def test_get_kb_virtual_ids_explicit_filter_skips_hidden_exclusion(
        self, neo4j_provider: Neo4jProvider
    ):
        """An explicit kb_ids list (a project chat reaching its own hidden KB)
        is honoured as-is, without the hidden predicate."""
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider._get_kb_virtual_ids("user-1", "org-1", kb_ids=["hidden-kb"])

        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "kb.id IN $kb_ids" in query
        assert "coalesce(kb.isHidden, false) = false" not in query

    @pytest.mark.asyncio
    async def test_get_accessible_kb_ids_excludes_hidden_by_default(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider._get_accessible_kb_ids("user-1", "org-1")
        params = neo4j_provider.client.execute_query.await_args.kwargs["parameters"]
        assert params["includeHidden"] is False

    @pytest.mark.asyncio
    async def test_get_accessible_kb_ids_includes_hidden_when_flagged(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider._get_accessible_kb_ids("user-1", "org-1", include_hidden=True)
        params = neo4j_provider.client.execute_query.await_args.kwargs["parameters"]
        assert params["includeHidden"] is True

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_returns_empty_when_user_missing(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value=None)  # type: ignore[method-assign]
        assert await neo4j_provider.get_accessible_virtual_record_ids("user-1", "org-1") == {}

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_scenario_both_filters(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})  # type: ignore[method-assign]
        # Mock get_gated_apps to return app documents with type information
        neo4j_provider.get_gated_apps = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                {"id": "conn-1", "type": "google"},
                {"id": "kb-uuid-auto", "type": "KB"},  # KB app with proper type
                {"id": "conn-2", "type": "jira"},
            ]
        )
        neo4j_provider._get_virtual_ids_for_connector = AsyncMock(  # type: ignore[method-assign]
            side_effect=[{"v1": "r1"}, {"v1": "r1-overwrite", "v2": "r2"}]
        )
        neo4j_provider._get_kb_virtual_ids = AsyncMock(return_value={"v3": "r3"})  # type: ignore[method-assign]

        result = await neo4j_provider.get_accessible_virtual_record_ids(
            "user-1",
            "org-1",
            filters={"apps": ["conn-1", "conn-2"], "kb": ["kb-1"], "topics": ["AI"]},
        )

        assert result == {"v1": "r1", "v2": "r2", "v3": "r3"}
        assert neo4j_provider._get_virtual_ids_for_connector.await_count == 2
        first_connector_call = neo4j_provider._get_virtual_ids_for_connector.await_args_list[0].args
        assert first_connector_call[2] == "conn-1"
        assert first_connector_call[3] == {"topics": ["AI"]}
        kb_call = neo4j_provider._get_kb_virtual_ids.await_args.args
        assert kb_call[2] == ["kb-1"]

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_scenario_only_kb(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "u1"})  # type: ignore[method-assign]
        neo4j_provider._get_user_app_ids = AsyncMock(return_value=["conn-1"])  # type: ignore[method-assign]
        neo4j_provider._get_virtual_ids_for_connector = AsyncMock()  # type: ignore[method-assign]
        neo4j_provider._get_kb_virtual_ids = AsyncMock(return_value={"vk": "rk"})  # type: ignore[method-assign]

        result = await neo4j_provider.get_accessible_virtual_record_ids(
            "user-1",
            "org-1",
            filters={"kb": ["kb-1"]},
        )

        assert result == {"vk": "rk"}
        neo4j_provider._get_virtual_ids_for_connector.assert_not_called()
        neo4j_provider._get_kb_virtual_ids.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_scenario_only_apps_skips_kb(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})  # type: ignore[method-assign]
        # Mock get_gated_apps to return both regular connector and KB app
        neo4j_provider.get_gated_apps = AsyncMock(  # type: ignore[method-assign]
            return_value=[
                {"id": "conn-1", "type": "google"},
                {"id": "kb-uuid-sys", "type": "KB"},  # KB app with proper type
            ]
        )
        neo4j_provider._get_virtual_ids_for_connector = AsyncMock(return_value={"v1": "r1"})  # type: ignore[method-assign]
        neo4j_provider._get_kb_virtual_ids = AsyncMock()  # type: ignore[method-assign]

        result = await neo4j_provider.get_accessible_virtual_record_ids(
            "user-1",
            "org-1",
            filters={"apps": ["conn-1"]},  # Only connector filter, no KB filter
        )

        assert result == {"v1": "r1"}
        neo4j_provider._get_virtual_ids_for_connector.assert_awaited_once()
        neo4j_provider._get_kb_virtual_ids.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_strict_scope_empty_filters_short_circuits(
        self, neo4j_provider: Neo4jProvider
    ):
        """strictScope with no apps/kb must never fall back to Scenario 3's
        'search everything the user can access'."""
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})  # type: ignore[method-assign]
        neo4j_provider.get_gated_apps = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"id": "conn-1", "type": "google"}]
        )
        neo4j_provider._get_virtual_ids_for_connector = AsyncMock()  # type: ignore[method-assign]
        neo4j_provider._get_kb_virtual_ids = AsyncMock()  # type: ignore[method-assign]

        result = await neo4j_provider.get_accessible_virtual_record_ids(
            "user-1",
            "org-1",
            filters={"strictScope": True},
        )

        assert result == {}
        neo4j_provider._get_virtual_ids_for_connector.assert_not_called()
        neo4j_provider._get_kb_virtual_ids.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_strict_scope_with_filters_still_queries(
        self, neo4j_provider: Neo4jProvider
    ):
        """strictScope only short-circuits an *empty* effective scope — an
        explicit kb/apps selection (e.g. a project's own hidden KB) still runs."""
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})  # type: ignore[method-assign]
        neo4j_provider.get_gated_apps = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"id": "hidden-kb", "type": "KB"}]
        )
        neo4j_provider._get_kb_virtual_ids = AsyncMock(return_value={"v1": "r1"})  # type: ignore[method-assign]

        result = await neo4j_provider.get_accessible_virtual_record_ids(
            "user-1",
            "org-1",
            filters={"strictScope": True, "kb": ["hidden-kb"]},
        )

        assert result == {"v1": "r1"}
        neo4j_provider._get_kb_virtual_ids.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_unreachable_app_is_only_offered_to_the_kb_query(
        self, neo4j_provider: Neo4jProvider
    ):
        """An id that is not one of the user's connectors may still be a
        Collection shared with them, so the KB query — which checks its own
        permission edges — decides. It is never queried as a connector."""
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})  # type: ignore[method-assign]
        neo4j_provider._get_user_app_ids = AsyncMock(return_value=["conn-1"])  # type: ignore[method-assign]
        neo4j_provider._get_virtual_ids_for_connector = AsyncMock()  # type: ignore[method-assign]
        neo4j_provider._get_kb_virtual_ids = AsyncMock(return_value={})  # type: ignore[method-assign]

        result = await neo4j_provider.get_accessible_virtual_record_ids(
            "user-1",
            "org-1",
            filters={"apps": ["not-accessible"]},
        )

        assert result == {}
        neo4j_provider._get_virtual_ids_for_connector.assert_not_called()
        assert neo4j_provider._get_kb_virtual_ids.await_args.args[2] == ["not-accessible"]

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_honours_a_collection_id_under_apps(
        self, neo4j_provider: Neo4jProvider
    ):
        """Collection-page chat sends `apps: [collectionId], kb: []`. `apps` and
        `kb` are one scope, so the Collection is searched rather than dropped."""
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})  # type: ignore[method-assign]
        neo4j_provider.get_gated_apps = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"id": "conn-1", "type": "google"}, {"id": "kb-1", "type": "KB"}]
        )
        neo4j_provider._get_virtual_ids_for_connector = AsyncMock()  # type: ignore[method-assign]
        neo4j_provider._get_kb_virtual_ids = AsyncMock(return_value={"vk": "rk"})  # type: ignore[method-assign]

        result = await neo4j_provider.get_accessible_virtual_record_ids(
            "user-1", "org-1", filters={"apps": ["kb-1"], "kb": []}
        )

        assert result == {"vk": "rk"}
        neo4j_provider._get_virtual_ids_for_connector.assert_not_called()
        assert neo4j_provider._get_kb_virtual_ids.await_args.args[2] == ["kb-1"]

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_honours_a_connector_id_under_kb(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})  # type: ignore[method-assign]
        neo4j_provider.get_gated_apps = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"id": "conn-1", "type": "google"}]
        )
        neo4j_provider._get_virtual_ids_for_connector = AsyncMock(return_value={"v1": "r1"})  # type: ignore[method-assign]
        neo4j_provider._get_kb_virtual_ids = AsyncMock(return_value={})  # type: ignore[method-assign]

        result = await neo4j_provider.get_accessible_virtual_record_ids(
            "user-1", "org-1", filters={"kb": ["conn-1"]}
        )

        assert result == {"v1": "r1"}
        assert neo4j_provider._get_virtual_ids_for_connector.await_args.args[2] == "conn-1"
        # Still offered to the KB query, which matches nothing for a connector
        # id: an id named under `kb` is only known to be a Collection by that
        # query, so skipping it would lose a Collection whose app type could
        # not be read.

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_agent_sentinel_alone_searches_nothing(
        self, neo4j_provider: Neo4jProvider
    ):
        """Reading NO_KB_SELECTED as "no scope" would search the whole corpus."""
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})  # type: ignore[method-assign]
        neo4j_provider.get_gated_apps = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"id": "conn-1", "type": "google"}]
        )
        neo4j_provider._get_virtual_ids_for_connector = AsyncMock(return_value={"v1": "r1"})  # type: ignore[method-assign]
        neo4j_provider._get_kb_virtual_ids = AsyncMock(return_value={})  # type: ignore[method-assign]

        result = await neo4j_provider.get_accessible_virtual_record_ids(
            "user-1", "org-1", filters={"apps": [], "kb": ["NO_KB_SELECTED"]}
        )

        assert result == {}
        neo4j_provider._get_virtual_ids_for_connector.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_connector_scope_runs_no_kb_query(
        self, neo4j_provider: Neo4jProvider
    ):
        """Every id is a connector, so there is nothing for the KB query to find."""
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})  # type: ignore[method-assign]
        neo4j_provider.get_gated_apps = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"id": "conn-1", "type": "google"}, {"id": "conn-2", "type": "jira"}]
        )
        neo4j_provider._get_virtual_ids_for_connector = AsyncMock(return_value={})  # type: ignore[method-assign]
        neo4j_provider._get_kb_virtual_ids = AsyncMock()  # type: ignore[method-assign]

        await neo4j_provider.get_accessible_virtual_record_ids(
            "user-1", "org-1", filters={"apps": ["conn-2", "conn-1"]}
        )

        neo4j_provider._get_kb_virtual_ids.assert_not_called()
        queried = [c.args[2] for c in neo4j_provider._get_virtual_ids_for_connector.await_args_list]
        assert queried == ["conn-2", "conn-1"], "each named app is read, in the scope's order (which copy a shared file maps to is the smallest record id, not this order)"

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_bare_string_scope_is_not_iterated(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})  # type: ignore[method-assign]
        neo4j_provider.get_gated_apps = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"id": "a", "type": "google"}]
        )
        neo4j_provider._get_virtual_ids_for_connector = AsyncMock(return_value={"v1": "r1"})  # type: ignore[method-assign]
        neo4j_provider._get_kb_virtual_ids = AsyncMock(return_value={"v2": "r2"})  # type: ignore[method-assign]

        result = await neo4j_provider.get_accessible_virtual_record_ids(
            "user-1", "org-1", filters={"apps": "a"}
        )

        assert result == {}
        neo4j_provider._get_virtual_ids_for_connector.assert_not_called()
        neo4j_provider._get_kb_virtual_ids.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_handles_task_exception_and_outer_exception(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1"})  # type: ignore[method-assign]
        neo4j_provider._get_user_app_ids = AsyncMock(return_value=["conn-1"])  # type: ignore[method-assign]
        neo4j_provider._get_virtual_ids_for_connector = AsyncMock(  # type: ignore[method-assign]
            side_effect=RuntimeError("task fail")
        )
        neo4j_provider._get_kb_virtual_ids = AsyncMock(return_value={"vk": "rk"})  # type: ignore[method-assign]

        partial = await neo4j_provider.get_accessible_virtual_record_ids("user-1", "org-1")
        assert partial == {"vk": "rk"}

        neo4j_provider.get_user_by_user_id = AsyncMock(side_effect=RuntimeError("outer fail"))  # type: ignore[method-assign]
        fallback = await neo4j_provider.get_accessible_virtual_record_ids("user-1", "org-1")
        assert fallback == {}

    @pytest.mark.asyncio
    async def test_get_records_by_record_ids_empty_success_and_exception(
        self, neo4j_provider: Neo4jProvider
    ):
        assert await neo4j_provider.get_records_by_record_ids([], "org-1") == []

        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"r": {"id": "r1"}}, {"x": "skip"}, {"r": {"id": "r2"}}]
        )
        neo4j_provider._neo4j_to_arango_node = MagicMock(  # type: ignore[method-assign]
            side_effect=[{"_key": "r1"}, {"_key": "r2"}]
        )
        rows = await neo4j_provider.get_records_by_record_ids(["r1", "r2"], "org-9")
        assert rows == [{"_key": "r1"}, {"_key": "r2"}]
        query_kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert query_kwargs["parameters"] == {"record_ids": ["r1", "r2"], "org_id": "org-9"}

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("records fail"))
        assert await neo4j_provider.get_records_by_record_ids(["r1"], "org-1") == []


class TestRecordRelationOperations:
    @pytest.mark.asyncio
    async def test_batch_upsert_node_relations_empty_edges_returns_true(
        self, neo4j_provider: Neo4jProvider
    ):
        assert await neo4j_provider.batch_upsert_node_relations([]) is True
        neo4j_provider.client.execute_query.assert_not_called()

    @pytest.mark.asyncio
    async def test_batch_upsert_node_relations_transforms_edges_and_executes(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"upserted": 2}])
        edges = [
            {
                "from_id": "r1",
                "to_id": "r2",
                "from_collection": "records",
                "to_collection": "records",
                "relationshipType": "FOREIGN_KEY",
                "constraintName": "fk_a",
                "sourceColumn": "user_id",
            },
            {
                "_from": "records/r3",
                "_to": "records/r4",
                "relationshipType": "DEPENDS_ON",
                "targetColumn": "id",
            },
        ]

        result = await neo4j_provider.batch_upsert_node_relations(edges, transaction="txn-rel")

        assert result is True
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["txn_id"] == "txn-rel"
        payload = kwargs["parameters"]["edges"]
        assert payload[0]["from_key"] == "r1"
        assert payload[0]["to_key"] == "r2"
        assert payload[0]["relationshipType"] == "FOREIGN_KEY"
        assert payload[0]["constraintName"] == "fk_a"
        assert payload[0]["props"]["sourceColumn"] == "user_id"
        assert payload[1]["from_key"] == "r3"
        assert payload[1]["to_key"] == "r4"
        assert payload[1]["constraintName"] == ""
        assert payload[1]["props"]["targetColumn"] == "id"

    @pytest.mark.asyncio
    async def test_keep_newer_compares_the_generation_after_the_relationships_write_lock(self, neo4j_provider: Neo4jProvider) -> None:
        """A generation read before the lock can be replaced by a newer build's commit while this waits, and the older build's properties
        would then overwrite it."""
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"upserted": 1}])
        await neo4j_provider.batch_upsert_node_relations([{"from_id": "r1", "to_id": "b2"}], keep_newer=True)
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert query.index("ON MATCH SET r.matchLock = true") < query.index("REMOVE r.matchLock") < query.index("r.buildGeneration, 0) >")
        await neo4j_provider.batch_upsert_node_relations([{"from_id": "r1", "to_id": "b2"}])
        assert "matchLock" not in neo4j_provider.client.execute_query.await_args.args[0]

    @pytest.mark.asyncio
    async def test_batch_upsert_node_relations_seeks_endpoints_by_label(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"upserted": 1}])

        await neo4j_provider.batch_upsert_node_relations([{"from_id": "r1", "to_id": "b2"}])

        query = neo4j_provider.client.execute_query.await_args.args[0]
        # Unlabelled endpoint matches cannot use the per-label id indexes.
        assert "MATCH (from)" not in query
        assert "MATCH (to)" not in query
        for pattern in (
            "OPTIONAL MATCH (fromRecord:Record {id: edge.from_key})",
            "OPTIONAL MATCH (fromBlock:Block {id: edge.from_key})",
            "OPTIONAL MATCH (toRecord:Record {id: edge.to_key})",
            "OPTIONAL MATCH (toBlock:Block {id: edge.to_key})",
        ):
            assert pattern in query
        assert "WHERE from IS NOT NULL AND to IS NOT NULL" in query

    @pytest.mark.asyncio
    async def test_batch_upsert_node_relations_raises_on_exception(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("upsert rel fail"))
        with pytest.raises(RuntimeError):
            await neo4j_provider.batch_upsert_node_relations([{"from_id": "r1", "to_id": "r2"}])

    @pytest.mark.asyncio
    async def test_get_child_record_ids_by_relation_type_success_and_exception(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {
                    "record_id": "c1",
                    "childTable": "orders",
                    "sourceColumn": "user_id",
                    "targetColumn": "id",
                },
                {"record_id": "c2"},
            ]
        )

        rows = await neo4j_provider.get_child_record_ids_by_relation_type(
            "p1", "FOREIGN_KEY", transaction="txn-child"
        )
        assert rows == [
            {"record_id": "c1", "childTable": "orders", "sourceColumn": "user_id", "targetColumn": "id"},
            {"record_id": "c2", "childTable": "", "sourceColumn": "", "targetColumn": ""},
        ]
        child_kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert child_kwargs["parameters"] == {"record_id": "p1", "relation_type": "FOREIGN_KEY", "limit": 2**31 - 1}
        assert child_kwargs["txn_id"] == "txn-child"

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("child fail"))
        assert await neo4j_provider.get_child_record_ids_by_relation_type("p1", "FOREIGN_KEY") == []

    @pytest.mark.asyncio
    async def test_get_virtual_record_ids_for_record_ids_empty_success_and_exception(
        self, neo4j_provider: Neo4jProvider
    ):
        assert await neo4j_provider.get_virtual_record_ids_for_record_ids([]) == {}

        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {"record_id": "r1", "virtualRecordId": "v1"},
                {"record_id": "r2", "virtualRecordId": "v2"},
            ]
        )
        result = await neo4j_provider.get_virtual_record_ids_for_record_ids(
            ["r1", "r2"], transaction="txn-vid"
        )
        assert result == {"r1": "v1", "r2": "v2"}
        kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert kwargs["parameters"] == {"record_ids": ["r1", "r2"]}
        assert kwargs["txn_id"] == "txn-vid"
        assert kwargs["plain"] is True

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("vid fail"))
        assert await neo4j_provider.get_virtual_record_ids_for_record_ids(["r1"]) == {}

    @pytest.mark.asyncio
    async def test_get_parent_record_ids_by_relation_type_success_and_exception(
        self, neo4j_provider: Neo4jProvider
    ):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[
                {
                    "record_id": "p1",
                    "parentTable": "users",
                    "sourceColumn": "user_id",
                    "targetColumn": "id",
                },
                {"record_id": "p2"},
            ]
        )

        rows = await neo4j_provider.get_parent_record_ids_by_relation_type(
            "c1", "FOREIGN_KEY", transaction="txn-parent"
        )
        assert rows == [
            {"record_id": "p1", "parentTable": "users", "sourceColumn": "user_id", "targetColumn": "id"},
            {"record_id": "p2", "parentTable": "", "sourceColumn": "", "targetColumn": ""},
        ]
        parent_kwargs = neo4j_provider.client.execute_query.await_args.kwargs
        assert parent_kwargs["parameters"] == {"record_id": "c1", "relation_type": "FOREIGN_KEY", "limit": 2**31 - 1}
        assert parent_kwargs["txn_id"] == "txn-parent"

        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("parent fail"))
        assert await neo4j_provider.get_parent_record_ids_by_relation_type("c1", "FOREIGN_KEY") == []


# ---------------------------------------------------------------------------
# get_filtered_connector_instances (Neo4j)
# ---------------------------------------------------------------------------


class TestNeo4jGetFilteredConnectorInstances:
    """Tests for Neo4jProvider.get_filtered_connector_instances."""

    @pytest.mark.asyncio
    async def test_no_scope_hides_a_limited_team_connector_the_limit_does_not_name(self, neo4j_provider: Neo4jProvider) -> None:
        """By the limit and not by the caller's links: a creator is shown theirs, linked or not."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[[{"total": 1}], [{"doc": {"id": "mine"}}]])
        await neo4j_provider.get_filtered_connector_instances(collection="App", edge_collection="orgAppRelation", org_id="org1", user_id="u1")
        call = neo4j_provider.client.execute_query.await_args_list[0]
        assert f"(doc.scope <> $team_scope OR {_cypher_access_limit_keeps('doc')})" in call.args[0]
        assert "accessible_team_ids" not in call.kwargs["parameters"]

    @pytest.mark.asyncio
    async def test_basic_no_filters_returns_two_tuple(self, neo4j_provider: Neo4jProvider):
        """Returns (list[dict], int) — 2-tuple, not 3."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 3}],
            [
                {"doc": {"id": "c1", "name": "Conn1", "nodeType": "App"}},
                {"doc": {"id": "c2", "name": "Conn2", "nodeType": "App"}},
                {"doc": {"id": "c3", "name": "Conn3", "nodeType": "App"}},
            ],
        ])
        result = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1"
        )
        assert isinstance(result, tuple)
        assert len(result) == 2
        docs, total = result
        assert total == 3
        assert len(docs) == 3

    @pytest.mark.asyncio
    async def test_personal_scope_filter(self, neo4j_provider: Neo4jProvider):
        """personal scope appends scope and createdBy conditions."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 1}],
            [{"doc": {"id": "p1", "name": "Personal", "nodeType": "App"}}],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", scope="personal"
        )
        assert total == 1

    @pytest.mark.asyncio
    async def test_team_scope_admin_skips_accessible_ids_lookup(self, neo4j_provider: Neo4jProvider):
        """is_admin=True skips _get_user_accessible_team_app_ids entirely."""
        neo4j_provider._get_user_accessible_team_app_ids = AsyncMock(return_value=[])
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 5}],
            [{"doc": {"id": f"t{i}", "name": f"T{i}", "nodeType": "App"}} for i in range(5)],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="admin1", scope="team", is_admin=True
        )
        assert total == 5
        neo4j_provider._get_user_accessible_team_app_ids.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_team_scope_non_admin_with_accessible_ids(self, neo4j_provider: Neo4jProvider):
        """Non-admin team scope pre-fetches accessible team IDs."""
        neo4j_provider._get_user_accessible_team_app_ids = AsyncMock(
            return_value=["id1", "id2"]
        )
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 2}],
            [
                {"doc": {"id": "id1", "name": "Team1", "nodeType": "App"}},
                {"doc": {"id": "id2", "name": "Team2", "nodeType": "App"}},
            ],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", scope="team", is_admin=False
        )
        assert total == 2
        assert len(docs) == 2
        neo4j_provider._get_user_accessible_team_app_ids.assert_awaited_once_with("user1", "org1", None)

    @pytest.mark.asyncio
    async def test_team_scope_non_admin_empty_ids_logs_warning(self, neo4j_provider: Neo4jProvider):
        """Warning is emitted when accessible team IDs list is empty for non-admin."""
        neo4j_provider._get_user_accessible_team_app_ids = AsyncMock(return_value=[])
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 0}],
            [],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user_no_edges", scope="team", is_admin=False
        )
        assert total == 0
        assert docs == []
        info_calls = neo4j_provider.logger.info.call_args_list
        assert any(
            len(call.args) >= 2 and "user_no_edges" in str(call.args[1])
            for call in info_calls
        )

    @pytest.mark.asyncio
    async def test_with_is_authenticated_filter_true(self, neo4j_provider: Neo4jProvider):
        """is_authenticated=True passes through to Cypher conditions."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 2}],
            [
                {"doc": {"id": "a1", "isAuthenticated": True, "nodeType": "App"}},
                {"doc": {"id": "a2", "isAuthenticated": True, "nodeType": "App"}},
            ],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", is_authenticated=True
        )
        assert total == 2
        assert neo4j_provider.client.execute_query.call_count == 2

    @pytest.mark.asyncio
    async def test_with_is_authenticated_filter_false(self, neo4j_provider: Neo4jProvider):
        """is_authenticated=False filters to unauthenticated connectors."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 1}],
            [{"doc": {"id": "unauth1", "isAuthenticated": False, "nodeType": "App"}}],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", is_authenticated=False
        )
        assert total == 1

    @pytest.mark.asyncio
    async def test_with_is_active_filter_true(self, neo4j_provider: Neo4jProvider):
        """is_active=True passes through to Cypher conditions."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 3}],
            [{"doc": {"id": f"a{i}", "isActive": True, "nodeType": "App"}} for i in range(3)],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", is_active=True
        )
        assert total == 3

    @pytest.mark.asyncio
    async def test_with_is_active_filter_false(self, neo4j_provider: Neo4jProvider):
        """is_active=False returns only inactive connectors."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 1}],
            [{"doc": {"id": "inactive1", "isActive": False, "nodeType": "App"}}],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", is_active=False
        )
        assert total == 1

    @pytest.mark.asyncio
    async def test_with_connector_type_filter(self, neo4j_provider: Neo4jProvider):
        """connector_type_filter narrows to a specific type."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 1}],
            [{"doc": {"id": "slack1", "type": "Slack", "nodeType": "App"}}],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", connector_type_filter="Slack"
        )
        assert total == 1

    @pytest.mark.asyncio
    async def test_with_search_filter(self, neo4j_provider: Neo4jProvider):
        """search param builds a regex condition on name/type/appGroup."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 1}],
            [{"doc": {"id": "gd1", "name": "Google Drive", "nodeType": "App"}}],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", search="google"
        )
        assert total == 1

    @pytest.mark.asyncio
    async def test_combined_filters(self, neo4j_provider: Neo4jProvider):
        """Multiple filters combined: is_authenticated + is_active + connector_type."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 1}],
            [{"doc": {"id": "c1", "type": "Jira", "isAuthenticated": True,
                      "isActive": True, "nodeType": "App"}}],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1",
            is_authenticated=True, is_active=True, connector_type_filter="Jira"
        )
        assert total == 1
        assert neo4j_provider.client.execute_query.call_count == 2

    @pytest.mark.asyncio
    async def test_exception_returns_empty_tuple(self, neo4j_provider: Neo4jProvider, caplog):
        """DB exception returns ([], 0) and logs the error once, without its text."""
        neo4j_provider.logger = logging.getLogger("tests.neo4j_provider.swallowed")
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("Neo4j down"))
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1"
        )
        assert docs == []
        assert total == 0
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR, "Neo4j down")
        assert fields["op"] == "get_filtered_connector_instances"

    @pytest.mark.asyncio
    async def test_empty_count_result_returns_zero_total(self, neo4j_provider: Neo4jProvider):
        """If count query returns empty list, total defaults to 0."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [],   # empty count result
            [],   # empty main result
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1"
        )
        assert total == 0
        assert docs == []

    @pytest.mark.asyncio
    async def test_exclude_kb_with_kb_connector_type(self, neo4j_provider: Neo4jProvider):
        """exclude_kb=True with kb_connector_type appends type exclusion condition."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[
            [{"total": 4}],
            [{"doc": {"id": f"c{i}", "nodeType": "App"}} for i in range(4)],
        ])
        docs, total = await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1",
            exclude_kb=True, kb_connector_type="KnowledgeBase"
        )
        assert total == 4

    @pytest.mark.asyncio
    async def test_configured_and_agent_filters_go_into_both_the_count_and_the_page(self, neo4j_provider: Neo4jProvider) -> None:
        """The total and the page must both leave out unconfigured or agent-off connectors."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[[{"total": 1}], []])

        await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", is_configured=True, is_agent_active=True,
        )

        assert neo4j_provider.client.execute_query.await_count == 2
        for call in neo4j_provider.client.execute_query.await_args_list:
            query, params = call.args[0], call.kwargs["parameters"]
            assert "coalesce(doc.isConfigured, false) = $is_configured" in query
            assert "coalesce(doc.isAgentActive, false) = $is_agent_active" in query
            assert params["is_configured"] is True
            assert params["is_agent_active"] is True

    @pytest.mark.asyncio
    async def test_only_the_page_query_is_sorted_with_a_tie_break(self, neo4j_provider: Neo4jProvider) -> None:
        """Pages are a stable slice; the count needs no order."""
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[[{"total": 1}], []])

        await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", skip=20, limit=10,
        )

        count_call, page_call = neo4j_provider.client.execute_query.await_args_list
        assert "ORDER BY doc.createdAtTimestamp DESC, doc.id" not in count_call.args[0]
        assert "ORDER BY doc.createdAtTimestamp DESC, doc.id" in page_call.args[0]

    @pytest.mark.asyncio
    async def test_registered_types_limit_both_the_count_and_the_page(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[[{"total": 1}], []])

        await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", allowed_connector_types=["Gmail", "Slack"],
        )

        for call in neo4j_provider.client.execute_query.await_args_list:
            assert "doc.type IN $allowed_connector_types" in call.args[0]
            assert call.kwargs["parameters"]["allowed_connector_types"] == ["Gmail", "Slack"]

    @pytest.mark.asyncio
    async def test_a_count_of_zero_reads_no_page(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"total": 0}])

        assert await neo4j_provider.get_filtered_connector_instances(
            collection="App", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", raise_on_error=True,
        ) == ([], 0)

        neo4j_provider.client.execute_query.assert_awaited_once()


# ---------------------------------------------------------------------------
# _get_user_accessible_team_app_ids (Neo4j)
# ---------------------------------------------------------------------------


class TestNeo4jGetUserAccessibleTeamAppIds:
    """Tests for Neo4jProvider._get_user_accessible_team_app_ids."""

    @pytest.mark.asyncio
    async def test_returns_ids_for_known_user(self, neo4j_provider: Neo4jProvider):
        """Happy path: returns list of app id strings."""
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"app_id": "app1"}, {"app_id": "app2"}]
        )
        result = await neo4j_provider._get_user_accessible_team_app_ids("user1", "org1")
        assert result == ["app1", "app2"]
        neo4j_provider.client.execute_query.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_user_has_no_team_edges(self, neo4j_provider: Neo4jProvider):
        """User exists but has no team app edges — returns []."""
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        result = await neo4j_provider._get_user_accessible_team_app_ids("user_no_edges", "org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_when_query_returns_none(self, neo4j_provider: Neo4jProvider):
        """Falsy query result (None) treated as empty list."""
        neo4j_provider.client.execute_query = AsyncMock(return_value=None)
        result = await neo4j_provider._get_user_accessible_team_app_ids("user1", "org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_propagates(self, neo4j_provider: Neo4jProvider):
        """DB errors propagate — they are NOT silently swallowed."""
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=RuntimeError("Connection refused")
        )
        with pytest.raises(RuntimeError, match="Connection refused"):
            await neo4j_provider._get_user_accessible_team_app_ids("user1", "org1")

    @pytest.mark.asyncio
    async def test_with_transaction_parameter(self, neo4j_provider: Neo4jProvider):
        """transaction kwarg is forwarded to client.execute_query."""
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"app_id": "app-txn"}]
        )
        result = await neo4j_provider._get_user_accessible_team_app_ids("user1", "org1", "txn-123")
        assert result == ["app-txn"]
        _, kwargs = neo4j_provider.client.execute_query.call_args
        assert kwargs.get("txn_id") == "txn-123"

    @pytest.mark.asyncio
    async def test_query_uses_userId_not_id(self, neo4j_provider: Neo4jProvider):
        """Cypher must look up the user by userId (MongoDB ID), not by id (graph key)."""
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider._get_user_accessible_team_app_ids("mongo-user-123", "org1")
        call_args = neo4j_provider.client.execute_query.call_args
        query = call_args[0][0] if call_args[0] else call_args.args[0]
        assert "userId" in query, "query must match on user.userId, not user.id"
        assert "{id:" not in query.replace(" ", ""), "query must not match on user.id"
# _validate_upload_context
# ---------------------------------------------------------------------------


class TestValidateUploadContext:
    """Tests for Neo4jProvider._validate_upload_context."""

    @pytest.mark.asyncio
    async def test_success_kb_root(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1", "userId": "u1"}
        )
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")

        result = await neo4j_provider._validate_upload_context("kb1", "u1", "org1")

        assert result["valid"] is True
        assert result["upload_target"] == "kb_root"
        assert result["user_role"] == "OWNER"

    @pytest.mark.asyncio
    async def test_success_folder(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1", "userId": "u1"}
        )
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")
        neo4j_provider.get_and_validate_folder_in_kb = AsyncMock(
            return_value={"_key": "f1", "path": "/reports"}
        )

        result = await neo4j_provider._validate_upload_context(
            "kb1", "u1", "org1", parent_folder_id="f1"
        )

        assert result["valid"] is True
        assert result["upload_target"] == "folder"
        assert result["parent_folder"]["_key"] == "f1"

    @pytest.mark.asyncio
    async def test_a_folder_in_the_trash_is_refused_and_says_so(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1", "userId": "u1"}
        )
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")
        neo4j_provider.get_and_validate_folder_in_kb = AsyncMock(
            return_value={"_key": "f1", "recordName": "Reports", "isDeleted": True}
        )

        result = await neo4j_provider._validate_upload_context(
            "kb1", "u1", "org1", parent_folder_id="f1"
        )

        assert result == {
            "valid": False,
            "success": False,
            "code": 409,
            "reason": "'Reports' is in Recently deleted, so you can't upload files to it. "
            "Restore it first, or choose another folder.",
        }

    @pytest.mark.asyncio
    async def test_user_not_found(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await neo4j_provider._validate_upload_context("kb1", "ghost", "org1")

        assert result["valid"] is False
        assert result["code"] == 404
        assert "ghost" in result["reason"]

    @pytest.mark.asyncio
    async def test_malformed_user_record_returns_500(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"userId": "u1"}
        )

        result = await neo4j_provider._validate_upload_context("kb1", "u1", "org1")

        assert result["valid"] is False
        assert result["code"] == 500
        assert "malformed" in result["reason"]

    @pytest.mark.asyncio
    async def test_reader_role_rejected_with_role_in_message(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1"}
        )
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value="READER")
        neo4j_provider._fetch_kb_name = AsyncMock(return_value="My KB")

        result = await neo4j_provider._validate_upload_context("kb1", "u1", "org1")

        assert result["valid"] is False
        assert result["code"] == 403
        assert "READER" in result["reason"]
        assert "My KB" in result["reason"]
        assert "OWNER or WRITER" in result["reason"]

    @pytest.mark.asyncio
    async def test_no_role_rejected_with_no_access_message(self, neo4j_provider: Neo4jProvider):
        """User with no KB role gets 404 to hide KB existence."""
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1"}
        )
        neo4j_provider.kb_exists = AsyncMock(return_value=True)
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value=None)

        result = await neo4j_provider._validate_upload_context("kb1", "u1", "org1")

        assert result["valid"] is False
        assert result["code"] == 404
        assert result["reason"] == "Knowledge base not found"

    @pytest.mark.asyncio
    async def test_folder_not_in_kb_names_the_kb_not_the_folder(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1"}
        )
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        neo4j_provider.get_and_validate_folder_in_kb = AsyncMock(return_value=None)
        neo4j_provider._fetch_kb_name = AsyncMock(return_value="Engineering Docs")

        result = await neo4j_provider._validate_upload_context(
            "kb1", "u1", "org1", parent_folder_id="wrong-folder"
        )

        assert result["valid"] is False
        assert result["code"] == 404
        assert "wrong-folder" not in result["reason"]
        assert result["reason"] == (
            "The folder was not found in knowledge base 'Engineering Docs' (kb1). "
            "The folder may not exist or may belong to a different knowledge base."
        )

    @pytest.mark.asyncio
    async def test_folder_not_in_kb_falls_back_to_the_kb_id(self, neo4j_provider: Neo4jProvider):
        """With no KB name, the KB id stands in; the folder id the client sent is not quoted."""
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1"}
        )
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        neo4j_provider.get_and_validate_folder_in_kb = AsyncMock(return_value=None)
        neo4j_provider._fetch_kb_name = AsyncMock(return_value=None)

        result = await neo4j_provider._validate_upload_context(
            "kb1", "u1", "org1", parent_folder_id="wrong-folder"
        )

        assert result["valid"] is False
        assert result["code"] == 404
        assert "wrong-folder" not in result["reason"]
        assert result["reason"] == (
            "The folder was not found in knowledge base kb1. "
            "The folder may not exist or may belong to a different knowledge base."
        )

    @pytest.mark.asyncio
    async def test_exception_returns_500(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(
            side_effect=RuntimeError("db timeout")
        )

        result = await neo4j_provider._validate_upload_context("kb1", "u1", "org1")

        assert result["valid"] is False
        assert result["code"] == 500


# ---------------------------------------------------------------------------
# validate_folder_for_upload (public interface method)
# ---------------------------------------------------------------------------


class TestValidateFolderForUpload:
    """Tests for Neo4jProvider.validate_folder_for_upload."""

    @pytest.mark.asyncio
    async def test_valid_folder_returns_valid(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1"}
        )
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        neo4j_provider.get_and_validate_folder_in_kb = AsyncMock(
            return_value={"_key": "f1", "path": "/docs"}
        )

        result = await neo4j_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="u1", org_id="org1"
        )

        assert result["valid"] is True
        assert result["upload_target"] == "folder"
        neo4j_provider.get_and_validate_folder_in_kb.assert_awaited_once_with("kb1", "f1")

    @pytest.mark.asyncio
    async def test_folder_not_in_kb_returns_404_naming_the_kb_only(self, neo4j_provider: Neo4jProvider):
        """Folder belongs to a different KB: 404 naming the KB, not the folder."""
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1"}
        )
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        neo4j_provider.get_and_validate_folder_in_kb = AsyncMock(return_value=None)
        neo4j_provider._fetch_kb_name = AsyncMock(return_value="Docs KB")

        result = await neo4j_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="foreign-folder", user_id="u1", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 404
        assert "foreign-folder" not in result["reason"]
        assert result["reason"] == (
            "The folder was not found in knowledge base 'Docs KB' (kb1). "
            "The folder may not exist or may belong to a different knowledge base."
        )

    @pytest.mark.asyncio
    async def test_nonexistent_folder_falls_back_to_the_kb_id(self, neo4j_provider: Neo4jProvider):
        """Completely unknown folder: 404 with the KB id; the folder id is not quoted."""
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1"}
        )
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")
        neo4j_provider.get_and_validate_folder_in_kb = AsyncMock(return_value=None)
        neo4j_provider._fetch_kb_name = AsyncMock(return_value=None)

        result = await neo4j_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="ghost", user_id="u1", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 404
        assert "ghost" not in result["reason"]
        assert result["reason"] == (
            "The folder was not found in knowledge base kb1. "
            "The folder may not exist or may belong to a different knowledge base."
        )

    @pytest.mark.asyncio
    async def test_reader_role_returns_403_with_role_in_message(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1"}
        )
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value="READER")
        neo4j_provider._fetch_kb_name = AsyncMock(return_value=None)

        result = await neo4j_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="u1", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 403
        assert "READER" in result["reason"]

    @pytest.mark.asyncio
    async def test_no_role_returns_403_without_role_none_text(self, neo4j_provider: Neo4jProvider):
        """User with no KB role gets 404 to hide KB existence."""
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1"}
        )
        neo4j_provider.kb_exists = AsyncMock(return_value=True)
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value=None)

        result = await neo4j_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="u1", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 404
        assert result["reason"] == "Knowledge base not found"

    @pytest.mark.asyncio
    async def test_user_not_found_returns_404(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await neo4j_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="unknown", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_writer_role_accepted(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "id": "uk1"}
        )
        neo4j_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")
        neo4j_provider.get_and_validate_folder_in_kb = AsyncMock(
            return_value={"_key": "f1", "path": "/shared"}
        )

        result = await neo4j_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="u1", org_id="org1"
        )

        assert result["valid"] is True
        assert result["user_role"] == "WRITER"

    @pytest.mark.asyncio
    async def test_db_error_returns_500(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.get_user_by_user_id = AsyncMock(
            side_effect=Exception("neo4j unreachable")
        )

        result = await neo4j_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="u1", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 500


class TestCreateRecordsDuplicateName:
    """Regression tests for in-batch duplicate-name dedup in ``_create_records``.

    The dedup key is scoped by destination parent folder, so the same file name
    in DIFFERENT folders within a single upload batch must NOT be skipped, while a
    true same-folder repeat IS skipped. This mirrors the per-folder scoping the
    Arango provider gets for free by calling ``_create_files_batch`` once per
    folder; Neo4j processes the whole batch in one loop, so the folder dimension
    must live in the key. Guards against a regression where two files named e.g.
    ``README.md`` in different subfolders were silently dropped as duplicates.
    """

    @staticmethod
    def _file(key: str, name: str, path: str, mime: str = "text/markdown") -> dict:
        return {
            "filePath": path,
            "record": {"_key": key, "recordName": name},
            "fileRecord": {
                "_key": f"f-{key}",
                "name": name,
                "mimeType": mime,
                "isFile": True,
            },
        }

    @pytest.fixture
    def provider_no_db_conflict(
        self, neo4j_provider: Neo4jProvider
    ) -> Neo4jProvider:
        # Isolate the in-batch dedup: the DB has no existing conflicts (empty
        # pre-fetched set), and node/edge writes are stubbed.
        neo4j_provider._fetch_existing_file_names_in_parent = AsyncMock(
            return_value=set()
        )
        neo4j_provider.batch_upsert_nodes = AsyncMock()
        neo4j_provider.batch_create_edges = AsyncMock()
        return neo4j_provider


class TestBatchUpdateConnectorStatus:
    @pytest.mark.asyncio
    async def test_empty_keys_skips_query(self, neo4j_provider: Neo4jProvider):
        result = await neo4j_provider.batch_update_connector_status(
            collection="apps",
            connector_keys=[],
            is_active=False,
            is_agent_active=False,
        )

        assert result == 0
        neo4j_provider.client.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_success_returns_updated_count(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"updated_count": 2}]
        )

        result = await neo4j_provider.batch_update_connector_status(
            collection="apps",
            connector_keys=["c1", "c2"],
            is_active=False,
            is_agent_active=False,
        )

        assert result == 2
        neo4j_provider.client.execute_query.assert_awaited_once()
        call_args = neo4j_provider.client.execute_query.call_args
        query = call_args[0][0]
        call_kwargs = call_args.kwargs
        assert call_kwargs["parameters"] == {
            "connector_ids": ["c1", "c2"],
            "is_active": False,
            "is_agent_active": False,
        }
        assert "MATCH (app:App" in query
        assert "isAgentActive" in query
        assert call_kwargs["txn_id"] is None

    @pytest.mark.asyncio
    async def test_uses_label_from_collection(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"updated_count": 1}]
        )

        with patch.object(neo4j_provider, "_get_label", return_value="CustomLabel") as mock_get_label:
            await neo4j_provider.batch_update_connector_status(
                collection="apps",
                connector_keys=["c1"],
                is_active=False,
                is_agent_active=False,
            )

        query = neo4j_provider.client.execute_query.call_args[0][0]
        assert "MATCH (app:CustomLabel" in query
        mock_get_label.assert_called_once_with("apps")

    @pytest.mark.asyncio
    async def test_passes_transaction_id(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            return_value=[{"updated_count": 1}]
        )

        await neo4j_provider.batch_update_connector_status(
            collection="apps",
            connector_keys=["c1"],
            is_active=True,
            is_agent_active=True,
            transaction="txn-123",
        )

        call_kwargs = neo4j_provider.client.execute_query.call_args.kwargs
        assert call_kwargs["txn_id"] == "txn-123"
        assert call_kwargs["parameters"]["is_active"] is True
        assert call_kwargs["parameters"]["is_agent_active"] is True

    @pytest.mark.asyncio
    async def test_exception_returns_zero(self, neo4j_provider: Neo4jProvider, caplog):
        neo4j_provider.logger = logging.getLogger("tests.neo4j_provider.swallowed")
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=Exception("neo4j error")
        )

        result = await neo4j_provider.batch_update_connector_status(
            collection="apps",
            connector_keys=["c1"],
            is_active=False,
            is_agent_active=False,
        )

        assert result == 0
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR, "neo4j error")
        assert fields["op"] == "batch_update_connector_status"


class TestListUserKnowledgeBases:
    @pytest.mark.asyncio
    async def test_success_returns_kbs_with_connector_id(
        self, neo4j_provider: Neo4jProvider
    ):
        kb_result = {
            "id": "kb1",
            "name": "KB1",
            "connectorId": "knowledgeBase_org1",
            "createdAtTimestamp": 1,
            "updatedAtTimestamp": 2,
            "createdBy": "u1",
            "userRole": "OWNER",
            "folders": [],
        }
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"result": kb_result}],
                [{"total": 1}],
                [{"permission": "OWNER"}],
            ]
        )

        kbs, total, filters = await neo4j_provider.list_user_knowledge_bases(
            "user1", "org1", skip=0, limit=10
        )

        assert len(kbs) == 1
        assert kbs[0]["connectorId"] == "knowledgeBase_org1"
        assert total == 1
        assert "permissions" in filters

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_query_includes_id_projection(
        self, neo4j_provider: Neo4jProvider
    ):
        """Verify KB query projects the id field (KB app UUID)"""
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[
                [{"result": {"id": "kb-uuid-1", "name": "KB1"}}],
                [{"total": 1}],
                [],
            ]
        )

        await neo4j_provider.list_user_knowledge_bases(
            "user1", "org1", skip=0, limit=10
        )

        main_query = neo4j_provider.client.execute_query.call_args_list[0][0][0]
        # With new KB architecture, id field is projected (not connectorId)
        assert "id: kb.id" in main_query

    @pytest.mark.asyncio
    async def test_query_excludes_hidden_kbs(self, neo4j_provider: Neo4jProvider):
        """Hidden KBs (e.g. a project's linked file collection) must never
        surface in the Collections listing."""
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[[], [{"total": 0}], []]
        )

        await neo4j_provider.list_user_knowledge_bases(
            "user1", "org1", skip=0, limit=10
        )

        main_query = neo4j_provider.client.execute_query.call_args_list[0][0][0]
        count_query = neo4j_provider.client.execute_query.call_args_list[1][0][0]
        # One filter after the direct and team arms are merged covers both.
        assert main_query.count("coalesce(kb.isHidden, false) = false") == 1
        assert count_query.count("coalesce(kb.isHidden, false) = false") == 1

    @pytest.mark.asyncio
    async def test_a_name_search_filters_the_knowledge_base_both_grants_bind(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        """Direct and team grants both bind the knowledge base as kb, so one filter covers a team-only grant."""
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=[[], [{"total": 0}], []]
        )

        await neo4j_provider.list_user_knowledge_bases(
            "user1", "org1", skip=0, limit=10, search="roadmap"
        )

        for call in neo4j_provider.client.execute_query.call_args_list[:2]:
            query = call[0][0]
            assert query.count("toLower(kb.name) CONTAINS toLower($search_term)") == 1
            assert "kb2" not in query

    @pytest.mark.asyncio
    async def test_folders_are_the_first_100_by_id_read_per_collection_of_the_page_and_say_when_there_are_more(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[[], [{"total": 0}], []])

        await neo4j_provider.list_user_knowledge_bases("user1", "org1", skip=0, limit=10)

        call = neo4j_provider.client.execute_query.call_args_list[0]
        query, params = call[0][0], call[1]["parameters"]
        assert params["folders_cap"] == 100 and params["folders_fetch"] == 101
        # The page of collections is cut before any folder is read, and each collection reads at most one folder more than the cap, in id order.
        assert query.index("LIMIT $limit") < query.index("MATCH (folderRecord:Record)")
        assert query.index("ORDER BY folderRecord.id") < query.index("LIMIT $folders_fetch") < query.index("RETURN collect({")
        assert "folders: folders[0..$folders_cap]" in query
        assert "foldersTruncated: size(folders) > $folders_cap" in query

    @pytest.mark.asyncio
    async def test_exception_raises(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(
            side_effect=Exception("neo4j error")
        )

        with pytest.raises(Exception, match="neo4j error"):
            await neo4j_provider.list_user_knowledge_bases("user1", "org1", skip=0, limit=10)


class TestGetAppPermissionRoleCypher:
    def test_returns_string(self, neo4j_provider: Neo4jProvider):
        """Verify _get_app_permission_role_cypher returns a string"""
        rpm = {"OWNER": 4, "WRITER": 3, "READER": 2, "COMMENTER": 1}
        cypher = neo4j_provider._get_app_permission_role_cypher("node", "u", rpm)
        assert isinstance(cypher, str)

    def test_contains_team_kb_permission_path(self, neo4j_provider: Neo4jProvider):
        """Verify Cypher contains team KB sharing logic (user→team PERMISSION + team→app PERMISSION TEAM)"""
        rpm = {"OWNER": 4, "WRITER": 3, "READER": 2, "COMMENTER": 1}
        cypher = neo4j_provider._get_app_permission_role_cypher("node", "u", rpm)

        # Check for team KB pattern: user→team (PERMISSION USER) + team→app (PERMISSION TEAM)
        assert "PERMISSION {type: 'USER'}" in cypher
        assert "PERMISSION {type: 'TEAM'}" in cypher
        assert 'team:Teams' in cypher
        assert cypher_team_grant_role("team_grant", "team_member", "node") in cypher

        # Check for team KB role variable
        assert 'team_kb_role' in cypher

        # Check it's in the CASE priority chain
        assert 'WHEN team_kb_role IS NOT NULL THEN team_kb_role' in cypher


class TestBuildTimeRangeConditions:
    """Test Neo4jProvider._build_time_range_conditions static method."""

    @staticmethod
    def _call(time_range, parameters=None, record_var="r"):
        if parameters is None:
            parameters = {}
        clause = Neo4jProvider._build_time_range_conditions(time_range, parameters, record_var)
        return clause, parameters

    def test_returns_empty_when_no_time_range(self):
        clause, params = self._call(None)
        assert clause == ""
        assert params == {}

    def test_returns_empty_when_empty_dict(self):
        clause, params = self._call({})
        assert clause == ""
        assert params == {}

    def test_source_created_after(self):
        clause, params = self._call({"source_created_after_ms": 1000})
        assert "r.sourceCreatedAtTimestamp >= $sourceCreatedAfterMs" in clause
        assert params["sourceCreatedAfterMs"] == 1000

    def test_source_created_before(self):
        clause, params = self._call({"source_created_before_ms": 2000})
        assert "r.sourceCreatedAtTimestamp <= $sourceCreatedBeforeMs" in clause
        assert params["sourceCreatedBeforeMs"] == 2000

    def test_source_updated_after(self):
        clause, params = self._call({"source_updated_after_ms": 3000})
        assert "r.sourceLastModifiedTimestamp >= $sourceUpdatedAfterMs" in clause
        assert params["sourceUpdatedAfterMs"] == 3000

    def test_source_updated_before(self):
        clause, params = self._call({"source_updated_before_ms": 4000})
        assert "r.sourceLastModifiedTimestamp <= $sourceUpdatedBeforeMs" in clause
        assert params["sourceUpdatedBeforeMs"] == 4000

    def test_multiple_bounds_combined(self):
        clause, params = self._call({
            "source_created_after_ms": 1000,
            "source_updated_before_ms": 5000,
        })
        assert "r.sourceCreatedAtTimestamp >= $sourceCreatedAfterMs" in clause
        assert "r.sourceLastModifiedTimestamp <= $sourceUpdatedBeforeMs" in clause
        assert params["sourceCreatedAfterMs"] == 1000
        assert params["sourceUpdatedBeforeMs"] == 5000

    def test_all_four_keys(self):
        params = {}
        tr = {
            "source_created_after_ms": 100,
            "source_created_before_ms": 200,
            "source_updated_after_ms": 300,
            "source_updated_before_ms": 400,
        }
        clause, params = self._call(tr, params)
        assert params["sourceCreatedAfterMs"] == 100
        assert params["sourceCreatedBeforeMs"] == 200
        assert params["sourceUpdatedAfterMs"] == 300
        assert params["sourceUpdatedBeforeMs"] == 400
        lines = [line.strip() for line in clause.strip().split("\n")]
        assert len(lines) == 4

    def test_custom_record_var(self):
        clause, params = self._call({"source_created_after_ms": 1000}, record_var="record")
        assert "record.sourceCreatedAtTimestamp >= $sourceCreatedAfterMs" in clause

    def test_clause_starts_with_and(self):
        clause, _ = self._call({"source_created_after_ms": 1000})
        assert clause.lstrip().startswith("AND ")

    def test_each_condition_starts_with_and(self):
        clause, _ = self._call({
            "source_created_after_ms": 1000,
            "source_created_before_ms": 2000,
        })
        for line in clause.strip().split("\n"):
            assert line.strip().startswith("AND "), f"Condition must start with AND: {line}"

    def test_mutates_parameters_in_place(self):
        """Caller-supplied parameters dict must be updated in place, not replaced."""
        params = {"userId": "u1"}
        self._call({"source_created_after_ms": 1000}, params)
        assert params["userId"] == "u1"
        assert params["sourceCreatedAfterMs"] == 1000


class TestTimeRangeThreading:
    """Verify time_range is threaded through get_accessible_virtual_record_ids without warning."""

    @pytest.mark.asyncio
    async def test_time_range_no_longer_logs_warning(self, neo4j_provider: Neo4jProvider):
        """After implementation, time_range should be applied, not warned about."""
        neo4j_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1", "userId": "u1"})
        neo4j_provider.get_gated_apps = AsyncMock(return_value=[])
        neo4j_provider.logger = MagicMock()

        await neo4j_provider.get_accessible_virtual_record_ids(
            user_id="u1",
            org_id="org1",
            time_range={"source_created_after_ms": 1000},
        )

        for call in neo4j_provider.logger.warning.call_args_list:
            assert "not yet supported" not in str(call), (
                "Warning about unsupported time_range should have been removed"
            )

    @pytest.mark.asyncio
    async def test_time_range_passed_to_kb_and_connector_dispatch(self, neo4j_provider: Neo4jProvider):
        """No filters scenario (Scenario 3) must forward time_range to both dispatch helpers."""
        neo4j_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "u1", "userId": "u1"}
        )
        neo4j_provider.get_gated_apps = AsyncMock(
            return_value=[{"id": "conn-1", "type": "DRIVE"}]
        )
        neo4j_provider.logger = MagicMock()

        time_range = {"source_created_after_ms": 1000}

        with patch.object(
            neo4j_provider, "_get_virtual_ids_for_connector", new_callable=AsyncMock, return_value={}
        ) as mock_conn, patch.object(
            neo4j_provider, "_get_kb_virtual_ids", new_callable=AsyncMock, return_value={}
        ) as mock_kb:
            await neo4j_provider.get_accessible_virtual_record_ids(
                user_id="u1", org_id="org1", time_range=time_range,
            )

        mock_conn.assert_called_once()
        assert mock_conn.call_args.kwargs.get("time_range") == time_range
        mock_kb.assert_called_once()
        assert mock_kb.call_args.kwargs.get("time_range") == time_range
class TestDeleteRecordsRecursiveOrphanParentClear:
    @pytest.mark.asyncio
    async def test_clears_orphan_parent_when_cascade_children_false(
        self, neo4j_provider: Neo4jProvider
    ):
        inventory = {
            "valid_root_keys": ["epic-1"],
            "records_with_type": [{
                "record": {
                    "id": "epic-1",
                    "recordName": "Epic",
                    "externalRecordId": "jira-epic-99",
                    "connectorId": "conn-1",
                },
                "type_doc": {},
            }],
        }
        neo4j_provider.begin_transaction = AsyncMock(return_value="txn1")
        neo4j_provider.commit_transaction = AsyncMock()
        queries: list[str] = []
        params_list: list[dict] = []

        async def exec_query(query, parameters=None, txn_id=None):
            queries.append(query)
            params_list.append(parameters or {})
            if "AS inventory" in query:
                return [{"inventory": inventory}]
            return []

        neo4j_provider.client.execute_query = AsyncMock(side_effect=exec_query)

        result = await neo4j_provider.delete_records_recursive(
            ["epic-1"], "conn-1", cascade_children=False
        )

        assert result["success"] is True
        clear_indexes = [
            i for i, q in enumerate(queries)
            if "SET survivor.externalParentId = null" in q
        ]
        assert len(clear_indexes) == 1
        clear_q = queries[clear_indexes[0]]
        clear_params = params_list[clear_indexes[0]]
        assert "BELONGS_TO" in clear_q
        assert "RecordGroup" in clear_q
        assert clear_params["parent_external_ids"] == ["jira-epic-99"]
        assert clear_params["connector_id"] == "conn-1"
        assert clear_params["deleted_ids"] == ["epic-1"]

    @pytest.mark.asyncio
    async def test_skips_orphan_clear_when_cascade_children_true(
        self, neo4j_provider: Neo4jProvider
    ):
        inventory = {
            "valid_root_keys": ["epic-1"],
            "records_with_type": [{
                "record": {
                    "id": "epic-1",
                    "recordName": "Epic",
                    "externalRecordId": "jira-epic-99",
                },
                "type_doc": {},
            }],
        }
        neo4j_provider.begin_transaction = AsyncMock(return_value="txn1")
        neo4j_provider.commit_transaction = AsyncMock()

        async def exec_query(query, parameters=None, txn_id=None):
            if "AS inventory" in query:
                return [{"inventory": inventory}]
            return []

        neo4j_provider.client.execute_query = AsyncMock(side_effect=exec_query)

        await neo4j_provider.delete_records_recursive(
            ["epic-1"], "conn-1", cascade_children=True
        )

        for call in neo4j_provider.client.execute_query.await_args_list:
            query = call.args[0] if call.args else call.kwargs.get("query", "")
            assert "SET survivor.externalParentId = null" not in query

    @pytest.mark.asyncio
    async def test_skips_orphan_clear_when_root_has_no_external_record_id(
        self, neo4j_provider: Neo4jProvider
    ):
        inventory = {
            "valid_root_keys": ["epic-1"],
            "records_with_type": [{
                "record": {
                    "id": "epic-1",
                    "recordName": "Epic",
                },
                "type_doc": {},
            }],
        }
        neo4j_provider.begin_transaction = AsyncMock(return_value="txn1")
        neo4j_provider.commit_transaction = AsyncMock()

        async def exec_query(query, parameters=None, txn_id=None):
            if "AS inventory" in query:
                return [{"inventory": inventory}]
            return []

        neo4j_provider.client.execute_query = AsyncMock(side_effect=exec_query)

        await neo4j_provider.delete_records_recursive(
            ["epic-1"], "conn-1", cascade_children=False
        )

        for call in neo4j_provider.client.execute_query.await_args_list:
            query = call.args[0] if call.args else call.kwargs.get("query", "")
            assert "SET survivor.externalParentId = null" not in query


class TestDeleteSingleRecord:
    @pytest.mark.asyncio
    async def test_empty_id(self, neo4j_provider: Neo4jProvider):
        result = await neo4j_provider.delete_single_record("")
        assert result["success"] is True
        assert result["total_requested"] == 0
        assert result["eventData"] is None

    @pytest.mark.asyncio
    async def test_found_with_event(self, neo4j_provider: Neo4jProvider):
        inventory = {
            "valid_root_keys": ["r1"],
            "records_with_type": [{
                "record": {
                    "id": "r1",
                    "recordName": "doc.pdf",
                    "virtualRecordId": "virt-1",
                    "connectorName": "GITHUB",
                    "origin": "CONNECTOR",
                },
                "type_doc": {},
            }],
        }
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"inventory": inventory}])
        with patch.object(neo4j_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(neo4j_provider, "commit_transaction", AsyncMock()), \
             patch.object(neo4j_provider, "_create_deleted_record_event_payload", AsyncMock(return_value={"recordId": "r1"})):
            result = await neo4j_provider.delete_single_record("r1")

        assert result["successfully_deleted"] == 1
        assert result["eventData"]["eventType"] == "deleteRecord"
        assert result["eventData"]["payloads"][0]["connectorName"] == "GITHUB"
        delete_queries = [c.args[0] for c in neo4j_provider.client.execute_query.await_args_list[1:]]
        assert any("DETACH DELETE t" in q for q in delete_queries)
        assert any("DETACH DELETE r" in q for q in delete_queries)

    @pytest.mark.asyncio
    async def test_missing_is_noop(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{
            "inventory": {"valid_root_keys": [], "records_with_type": []},
        }])
        with patch.object(neo4j_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(neo4j_provider, "commit_transaction", AsyncMock()) as mock_commit:
            result = await neo4j_provider.delete_single_record("missing")

        mock_commit.assert_awaited_once()
        assert result["success"] is True
        assert result["successfully_deleted"] == 0
        assert result["eventData"] is None
        assert neo4j_provider.client.execute_query.await_count == 1

    @pytest.mark.asyncio
    async def test_no_virtual_record_id(self, neo4j_provider: Neo4jProvider):
        inventory = {
            "valid_root_keys": ["r1"],
            "records_with_type": [{
                "record": {"id": "r1", "recordName": "draft.txt", "connectorName": "GITHUB", "origin": "CONNECTOR"},
                "type_doc": {},
            }],
        }
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"inventory": inventory}])
        with patch.object(neo4j_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(neo4j_provider, "commit_transaction", AsyncMock()):
            result = await neo4j_provider.delete_single_record("r1")

        assert result["successfully_deleted"] == 1
        assert result["eventData"] is None

    @pytest.mark.asyncio
    async def test_db_error_rolls_back(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(side_effect=RuntimeError("query failed"))
        with patch.object(neo4j_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(neo4j_provider, "rollback_transaction", AsyncMock()) as mock_rb:
            result = await neo4j_provider.delete_single_record("r1")

        assert result["success"] is False
        assert result["code"] == 500
        mock_rb.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_external_transaction_not_committed(self, neo4j_provider: Neo4jProvider):
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{
            "inventory": {"valid_root_keys": [], "records_with_type": []},
        }])
        with patch.object(neo4j_provider, "begin_transaction", AsyncMock()) as mock_begin, \
             patch.object(neo4j_provider, "commit_transaction", AsyncMock()) as mock_commit:
            await neo4j_provider.delete_single_record("r1", transaction="ext-txn")

        mock_begin.assert_not_awaited()
        mock_commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# Team member listing must exclude removed (isActive = false) users
# ---------------------------------------------------------------------------


class TestTeamQueriesExcludeInactiveUsers:
    """Member listing must skip removed users (isActive = false) and must not
    emit a placeholder member when an OPTIONAL MATCH yields no active member."""

    @staticmethod
    def _member_query(neo4j_provider: Neo4jProvider) -> str:
        # get_user_teams issues a count query first; the member projection is
        # always in the last executed query for all three team methods.
        return neo4j_provider.client.execute_query.call_args_list[-1].args[0]

    @staticmethod
    def _assert_guarded(query: str) -> None:
        assert "member_user.isActive = true" in query
        assert "CASE WHEN member_user IS NULL THEN null ELSE" in query
        assert "END) AS" in query

    @pytest.mark.asyncio
    async def test_get_team_with_users_filters_inactive(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.get_team_with_users("t1", "org1", "uk1")
        self._assert_guarded(self._member_query(neo4j_provider))

    @pytest.mark.asyncio
    async def test_get_user_teams_filters_inactive(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.get_user_teams("uk1")
        calls = neo4j_provider.client.execute_query.call_args_list
        assert len(calls) == 2
        assert "isActive" not in calls[0].args[0]  # count query counts teams, not members
        self._assert_guarded(calls[1].args[0])

    @pytest.mark.asyncio
    async def test_get_team_users_filters_inactive(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.get_team_users("t1", "org1", "uk1")
        self._assert_guarded(self._member_query(neo4j_provider))


class TestTeamsForAnOrgAdministrator:
    @pytest.mark.asyncio
    async def test_one_team_grants_every_flag_to_an_admin(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.get_team_with_users("t1", "org1", "uk1", is_org_admin=True)
        call = neo4j_provider.client.execute_query.call_args
        assert call.kwargs["parameters"]["is_org_admin"] is True
        assert "canEdit: CASE WHEN $is_org_admin OR" in call.args[0]
        assert "team.id <> ('all_' + team.orgId)" in call.args[0]

    @pytest.mark.asyncio
    async def test_an_admin_lists_every_team_in_the_org(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[[{"total_count": 1}], []])
        await neo4j_provider.get_user_teams("uk1", search="dev", org_id="org1", is_org_admin=True)
        count_call, list_call = neo4j_provider.client.execute_query.call_args_list
        for call in (count_call, list_call):
            assert "{orgId: $org_id}" in call.args[0]
            assert call.kwargs["parameters"]["org_id"] == "org1"
        assert list_call.kwargs["parameters"]["is_org_admin"] is True

    @pytest.mark.asyncio
    async def test_a_member_lists_their_own_teams(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(side_effect=[[{"total_count": 0}], []])
        await neo4j_provider.get_user_teams("uk1", org_id="org1")
        count_call, list_call = neo4j_provider.client.execute_query.call_args_list
        assert "$org_id" not in list_call.args[0]
        assert list_call.kwargs["parameters"]["is_org_admin"] is False

    @pytest.mark.asyncio
    async def test_find_team_by_name_is_trimmed_and_case_blind(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"result": {"id": "t2", "name": "QA"}}])
        found = await neo4j_provider.find_team_by_name("org1", "  qA ", exclude_team_id="t1")
        assert found == {"id": "t2", "name": "QA"}
        call = neo4j_provider.client.execute_query.call_args
        assert call.kwargs["parameters"] == {"org_id": "org1", "name": "qa", "exclude_team_id": "t1"}
        assert "toLower(trim(toString(team.name))) = $name" in call.args[0]

    @pytest.mark.asyncio
    async def test_find_team_by_name_no_match(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        assert await neo4j_provider.find_team_by_name("org1", "x") is None

class TestExternalCollaboratorBrowse:
    """What an external collaborator is shown in a connector: the records shared with
    them directly, whose container they cannot see. The listing places such a node
    beside the App's own children (a chain-top); where it is placed is decided in
    ``tests/unit/test_kh_chain_tops.py``. These pin what feeds that for an external
    collaborator: the gate, the grants and the two parent directions."""

    @pytest.fixture(autouse=True)
    def _legacy_browse(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The browse statements pinned here are the legacy browse's; split is the default (docs/knowledge-hub-browse.md).
        monkeypatch.setenv("KH_BROWSE_MODE", "legacy")

    @pytest.fixture
    def provider(self):
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        p.client = AsyncMock()
        p.client.execute_query = AsyncMock(return_value=[])
        return p

    def test_a_membership_edge_passes_the_connector_gate(self, provider):
        """An external collaborator holds no permission on the App, only the
        USER_APP_RELATION edge the sync writes; without it the listing is empty."""
        assert "(grantee)-[gateRel:USER_APP_RELATION]->(gatedApp:App)" in provider._kh_gate_cypher()

    def test_candidates_include_group_role_team_grants(self, provider):
        """Access via a group must count, or the reaper and browse disagree about who
        is reachable."""
        grants = provider._kh_v3_connector_grants_cypher()
        assert "OPTIONAL MATCH (u)-[:PERMISSION {type: 'USER'}]->(kh_b:Group|Role|Teams)" in grants
        assert "UNWIND [u] + kh_badges + kh_orgs AS kh_grantee" in grants
        assert "(kh_grantee)-[kh_ge:PERMISSION]->(kh_g:Record|RecordGroup)" in grants

    @pytest.mark.asyncio
    async def test_both_parent_directions_are_followed(self, provider):
        """Parent folder: NODE_RELATION backwards. Record group: BELONGS_TO forwards. A
        candidate is hoisted only when neither opens."""
        await provider._kh_v3_chain_top_candidates("app1", ["r1"], None)
        query = provider.client.execute_query.await_args.args[0]
        assert "[(p)-[r:NODE_RELATION]->(c)" in query
        assert "[(c)-[:BELONGS_TO]->(kh_og:RecordGroup) | kh_og]" in query

    @pytest.mark.asyncio
    async def test_hoisted_nodes_are_listed_with_the_children_of_the_app(self, provider):
        provider._kh_v3_chain_tops = AsyncMock(return_value={"app1": [{"id": "r9"}, {"id": "g9"}]})

        await provider.get_knowledge_hub_connector_page_v3(
            "app1", "org1", ["uk1"], ["app1"], ["r9", "g9"], flatten=False,
        )

        call = provider.client.execute_query.await_args
        assert "WITH app, allNodes + [kh_x IN kh_placed WHERE NOT kh_x IN allNodes] AS allNodes" in call.args[0]      # each once
        assert call.kwargs["parameters"]["kh_lists"]["kh_placed"] == ["r9", "g9"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("start", [None, "f1"])
    async def test_the_stubs_are_read_once_after_the_children_are_collected(self, provider, start) -> None:
        """Joined to the collect in one WITH, the planner read the start's children for the stubs once per child: 25M rows and a timeout
        on a 5k-record folder. In a WITH of its own it runs once per page."""
        provider._kh_v3_connector_and_size = AsyncMock(return_value=("app1", 1))
        await provider.get_knowledge_hub_connector_page_v3(
            "app1", "org1", ["uk1"], ["app1"], ["r9"], flatten=False,
            **({"start_id": start, "start_type": "folder"} if start else {}),
        )
        query = next(c.args[0] for c in provider.client.execute_query.await_args_list if "kh_sn IN" in c.args[0])
        with_stubs = next(line for line in query.splitlines() if "kh_sn IN" in line)
        assert "collect(" not in with_stubs
        assert ("collect(DISTINCT na) AS rawNodes" if start else "collect(DISTINCT ca) AS allNodes") in query


    @pytest.mark.asyncio
    @pytest.mark.parametrize(("max_depth", "bounded"), [(2, True), (50, False)])
    async def test_a_bounded_flatten_from_the_app_keeps_every_arm_within_the_depth(
        self, provider, max_depth, bounded,
    ) -> None:
        """The declared, seed and collection arms do not begin at the App; a bound
        on the walk alone would let them return nodes deeper than the request."""
        await provider.get_knowledge_hub_connector_page_v3(
            "app1", "org1", ["uk1"], ["app1"], ["r9"], flatten=True, max_depth=max_depth,
        )
        query = provider.client.execute_query.await_args.args[0]
        assert ("{1,2}" in query and "{1,1}" in query and "NOT EXISTS" in query) is bounded
        assert ("[kh_x IN allNodes WHERE kh_x IN within] AS allNodes" in query) is bounded

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("max_depth", "precomputed"), [(2, False), (50, True)])
    async def test_a_bounded_flatten_never_reads_the_precomputed_listing(
        self, provider, max_depth, precomputed,
    ) -> None:
        """The precomputed listing holds the whole connector, so it cannot honour a depth."""
        from app.services.graph_db.neo4j import kh_scope

        provider._kh_scope_mode = AsyncMock(return_value="on")
        provider._kh_listing_state_ready = AsyncMock(return_value=True)
        with patch.object(kh_scope, "page_payload", AsyncMock(side_effect=kh_scope.Fallback("test"))) as payload:
            await provider.get_knowledge_hub_connector_page_v3(
                "app1", "org1", ["uk1"], ["app1"], ["r9"], flatten=True, max_depth=max_depth,
            )
        assert payload.await_count == int(precomputed)

    @pytest.mark.asyncio
    async def test_a_flatten_from_the_app_at_depth_one_has_no_zero_length_quantifier(self, provider) -> None:
        await provider.get_knowledge_hub_connector_page_v3(
            "app1", "org1", ["uk1"], ["app1"], ["r9"], flatten=True, max_depth=1,
        )
        query = provider.client.execute_query.await_args.args[0]
        assert "{0,0}" not in query and "WITH byHierarchy, [app] AS shorter" in query

    @pytest.mark.asyncio
    async def test_a_flatten_from_a_folder_bounds_its_one_walk(self, provider) -> None:
        provider._kh_v3_scoped_start_access = AsyncMock(return_value=(True, [], []))
        provider._kh_v3_connector_and_size = AsyncMock(return_value=("app1", 1))
        await provider.get_knowledge_hub_connector_page_v3(
            "app1", "org1", ["uk1"], ["app1"], ["r9"], flatten=True, max_depth=2,
            start_id="f1", start_type="record",
        )
        queries = [c.args[0] for c in provider.client.execute_query.await_args_list]
        assert any("){1,2} (na)" in q for q in queries)


class TestPersonMigrationAndReaper:
    """Phase 5 (Person -> User) and Phase 6 (reaping stale external membership)."""

    @pytest.fixture
    def provider(self):
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        return object.__new__(Neo4jProvider)

    def test_reaper_matches_browse_candidates(self, provider):
        """The reaper's "still has a grant" test must recognise every access path browse
        hoists on (the grants the listing reads for its chain-tops).

        This is the invariant most likely to rot, and it fails silently in the worst
        direction: drop the group/role/team hop here and the reaper deletes membership
        for collaborators whose access is entirely real, so their shared records vanish
        from the tree with nothing in the logs.
        """
        reaper = provider._external_grant_exists_cypher("principal", "app")
        browse = provider._kh_v3_connector_grants_cypher()

        # Both hops present in the reaper.
        assert "-[:PERMISSION {type: 'USER'}]->(granted)" in reaper
        assert "-[:PERMISSION {type: 'USER'}]->(via)-[:PERMISSION]->(granted)" in reaper

        # Same principal kinds browse accepts for the indirect hop.
        assert "(u)-[:PERMISSION {type: 'USER'}]->(kh_b:Group|Role|Teams)" in browse
        for label in ("Group", "Role", "Teams"):
            assert f"via:{label}" in reaper, f"reaper ignores {label} grants"

        # Both scope to the app, so a grant on another connector cannot keep membership
        # alive here.
        assert "granted.connectorId = app.id" in reaper
        assert "kh_g.connectorId = $connector_id" in browse

        # Soft-deleted grants must not keep membership alive — browse already drops them.
        assert "coalesce(granted.isDeleted, false) = false" in reaper
        assert "NOT coalesce(kh_g.isDeleted, false)" in browse

    # -- rendered-query assertions -------------------------------------------------
    #
    # These render the query the way the driver would see it and then execute the method
    # against a mocked client. Asserting on inspect.getsource() instead would pass on
    # `{crm_types}` -- the literal template text -- and so would keep passing if the
    # substitution broke.

    @pytest.fixture
    def mocked(self):
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        p.client = AsyncMock()
        return p

    @pytest.mark.parametrize(("limit", "env", "want"), [
        (120.0, None, 120_000), (60.0, None, 60_000), (900.0, None, 120_000), (900.0, "300", 300_000), (120.0, "600", 120_000), (900.0, "0", 120_000),
    ])
    def test_the_reaper_s_horizon_is_a_grace_no_longer_than_a_transaction_can_last(self, mocked, monkeypatch, limit, env, want) -> None:
        """A longer limit for one write does not keep a stale flagged membership that much longer."""
        mocked.client._transaction_timeout = limit
        if env is None:
            monkeypatch.delenv("NEO4J_REAP_HORIZON_SECONDS", raising=False)
        else:
            monkeypatch.setenv("NEO4J_REAP_HORIZON_SECONDS", env)
        assert mocked._reap_horizon_ms() == want

    @pytest.mark.parametrize(("oldest", "waits"), [
        (None, 125_000), (30_000, 125_000), (500_000, 505_000), (899_000, 904_000), (2_000_000, 905_000), (RuntimeError("no such command"), 905_000),
    ], ids=["none is open", "a young one", "one open at the mark", "one about to end", "one without a limit", "the server cannot say"])
    async def test_a_mark_an_open_transaction_is_older_than_is_not_swept(self, mocked, monkeypatch, oldest, waits) -> None:
        monkeypatch.delenv("NEO4J_REAP_HORIZON_SECONDS", raising=False)
        mocked.client._transaction_timeout = 900.0
        mocked.client.execute_query.side_effect = [oldest if isinstance(oldest, Exception) else [{"oldest": oldest}]]
        assert await mocked._reap_cutoff_ms(10_000_000) == 10_000_000 - waits
        assert "txn_id" not in mocked.client.execute_query.await_args.kwargs      # a refusal inside the caller's transaction would end it

    async def test_a_question_no_connection_is_free_for_is_given_up_soon(self, mocked, monkeypatch) -> None:
        """The caller's transaction may hold the last connection of the pool: the driver would wait 30 seconds and more for another one."""
        monkeypatch.delenv("NEO4J_REAP_HORIZON_SECONDS", raising=False)
        monkeypatch.setattr(mocked, "_REAP_QUESTION_SECONDS", 0.05)
        mocked.client._transaction_timeout = 900.0

        async def no_connection_is_free(*_: object) -> None:
            await asyncio.sleep(3600)

        mocked.client.execute_query.side_effect = no_connection_is_free
        assert await asyncio.wait_for(mocked._reap_cutoff_ms(10_000_000), 5) == 10_000_000 - 905_000

    async def test_where_no_transaction_outlasts_the_horizon_the_server_is_not_asked(self, mocked, monkeypatch) -> None:
        monkeypatch.delenv("NEO4J_REAP_HORIZON_SECONDS", raising=False)
        mocked.client._transaction_timeout = 120.0
        assert await mocked._reap_cutoff_ms(10_000_000) == 10_000_000 - 125_000
        mocked.client.execute_query.assert_not_awaited()

    @pytest.mark.parametrize(("env", "want"), [(None, 600_000), ("30", 30_000), ("0", 0)])
    def test_without_a_transaction_timeout_the_reaper_s_horizon_is_the_grace_setting(self, mocked, monkeypatch, env, want) -> None:
        """No transaction timeout must not mean never removing: a stale flagged membership keeps opening the app's org-wide grants. The
        grace (NEO4J_REAP_HORIZON_SECONDS, default 600 s) applies instead; only setting it to 0 turns the removal off."""
        mocked.client._transaction_timeout = 0
        if env is None:
            monkeypatch.delenv("NEO4J_REAP_HORIZON_SECONDS", raising=False)
        else:
            monkeypatch.setenv("NEO4J_REAP_HORIZON_SECONDS", env)
        assert mocked._reap_horizon_ms() == want

    @staticmethod
    def _query_of(mock_client):
        return mock_client.execute_query.await_args.args[0]

    @staticmethod
    def _params_of(mock_client):
        return mock_client.execute_query.await_args.kwargs["parameters"]

    @pytest.mark.asyncio
    async def test_migration_reports_migrated_mode(self, mocked):
        from app.config.constants.arangodb import PersonMigrationMode

        mocked.client.execute_query.return_value = [
            {"mode": "migrated", "moved_permissions": 3, "moved_app_relations": 1}
        ]
        assert (
            await mocked.migrate_person_to_user("A@Corp.com", "user-1", "org-1")
            == PersonMigrationMode.MIGRATED
        )

    @pytest.mark.asyncio
    async def test_migration_reports_split_mode(self, mocked):
        from app.config.constants.arangodb import PersonMigrationMode

        mocked.client.execute_query.return_value = [
            {"mode": "split", "moved_permissions": 2, "moved_app_relations": 1}
        ]
        assert (
            await mocked.migrate_person_to_user("a@corp.com", "user-1", "org-1")
            == PersonMigrationMode.SPLIT
        )

    @pytest.mark.asyncio
    async def test_migration_returns_none_when_no_person_exists(self, mocked):
        """The ordinary case for anyone who was never an external collaborator. It must
        not look like a failure -- both call sites run on every new user."""
        mocked.client.execute_query.return_value = []
        assert await mocked.migrate_person_to_user("a@corp.com", "user-1", "org-1") is None

    @pytest.mark.asyncio
    async def test_migration_matches_person_on_lowercased_email(self, mocked):
        """Person.email is normalised at rest (Phase 1), so an exact match against a
        mixed-case address would silently find nothing and skip the migration."""
        mocked.client.execute_query.return_value = [{"mode": "migrated"}]
        await mocked.migrate_person_to_user("Mixed@Case.COM", "user-1", "org-1")
        assert self._params_of(mocked.client)["email"] == "mixed@case.com"

    @pytest.mark.asyncio
    async def test_migration_matches_person_on_org_id(self, mocked):
        """Person is org-scoped like User: matching on email alone would let this user
        adopt another org's Person node."""
        mocked.client.execute_query.return_value = [{"mode": "migrated"}]
        await mocked.migrate_person_to_user("a@corp.com", "user-1", "org-1")
        assert self._params_of(mocked.client)["org_id"] == "org-1"
        q = self._query_of(mocked.client)
        assert "{email: $email, orgId: $org_id}" in q

    @pytest.mark.asyncio
    async def test_migration_mode_literals_come_from_the_constants(self, mocked):
        """The CASE arms are bound as parameters rather than written into the Cypher, so
        the strings the query returns cannot drift from what callers compare against."""
        from app.config.constants.arangodb import PersonMigrationMode

        mocked.client.execute_query.return_value = [{"mode": "migrated"}]
        await mocked.migrate_person_to_user("a@corp.com", "user-1", "org-1")
        params = self._params_of(mocked.client)
        assert params["split"] == PersonMigrationMode.SPLIT
        assert params["migrated"] == PersonMigrationMode.MIGRATED

    @pytest.mark.asyncio
    async def test_migration_checks_crm_edges_in_both_directions(self, mocked):
        """memberOf points away from the Person; lead and contact point at it. A directed
        check would miss two of the three and delete a Salesforce contact outright."""
        mocked.client.execute_query.return_value = [{"mode": "migrated"}]
        await mocked.migrate_person_to_user("a@corp.com", "user-1", "org-1")
        q = self._query_of(mocked.client)
        assert "EXISTS { (p)-[:MEMBER_OF|LEAD|CONTACT]-() }" in q
        assert "(p)-[:MEMBER_OF|LEAD|CONTACT]->()" not in q

    @pytest.mark.asyncio
    async def test_migration_moves_exactly_the_transferable_edges(self, mocked):
        """CRM edges are what identify the Person as a contact. Moving one would make a
        split indistinguishable from a migration and strand the CRM history."""
        from app.config.constants.arangodb import (
            PERSON_CRM_EDGES,
            PERSON_TRANSFERABLE_EDGES,
        )
        from app.config.constants.neo4j import edge_collection_to_relationship

        mocked.client.execute_query.return_value = [{"mode": "migrated"}]
        await mocked.migrate_person_to_user("a@corp.com", "user-1", "org-1")
        q = self._query_of(mocked.client)

        for edge in PERSON_TRANSFERABLE_EDGES:
            rel = edge_collection_to_relationship(edge)
            assert f"MATCH (p)-[r:{rel}]->(target)" in q
            assert f"MERGE (u)-[moved:{rel}]->(target)" in q
        for edge in PERSON_CRM_EDGES:
            rel = edge_collection_to_relationship(edge)
            assert f"MERGE (u)-[moved:{rel}]->" not in q

    @pytest.mark.asyncio
    async def test_migration_preserves_existing_user_edges_on_collision(self, mocked):
        """MERGE matches any User->target edge of that type. Copying Person properties
        onto it would replace OWNER with READER and isExternalUser False with True.
        ON CREATE copies only when the User has no edge; the Person's copy is still
        deleted either way."""
        from app.config.constants.arangodb import PERSON_TRANSFERABLE_EDGES
        from app.config.constants.neo4j import edge_collection_to_relationship

        mocked.client.execute_query.return_value = [{"mode": "migrated"}]
        await mocked.migrate_person_to_user("a@corp.com", "user-1", "org-1")
        q = self._query_of(mocked.client)

        assert "SET moved += properties(r)" not in q
        for edge in PERSON_TRANSFERABLE_EDGES:
            rel = edge_collection_to_relationship(edge)
            assert (
                f"MERGE (u)-[moved:{rel}]->(target)\n"
                "                ON CREATE SET moved = properties(r)\n"
                "                DELETE r"
            ) in q

    @pytest.mark.asyncio
    async def test_migration_deletes_person_only_when_not_crm(self, mocked):
        mocked.client.execute_query.return_value = [{"mode": "migrated"}]
        await mocked.migrate_person_to_user("a@corp.com", "user-1", "org-1")
        q = self._query_of(mocked.client)
        assert "WITH p WHERE NOT is_crm" in q
        assert "DETACH DELETE p" in q
        # Aggregation, not a bare RETURN: a zero-row CALL deletes the outer row, so the
        # method would report None for a migration that actually happened.
        assert "RETURN count(*) AS deleted" in q

    @pytest.mark.asyncio
    async def test_migration_propagates_failure(self, mocked):
        """Unlike the reaper this raises, so the caller can decide -- both call sites
        catch it and continue, but silently returning None would report a migration that
        never happened."""
        mocked.client.execute_query.side_effect = RuntimeError("db down")
        with pytest.raises(RuntimeError):
            await mocked.migrate_person_to_user("a@corp.com", "user-1", "org-1")

    @pytest.mark.asyncio
    async def test_reaper_returns_reaped_count(self, mocked):
        mocked.client.execute_query.return_value = [{"reaped_people": 4}]
        assert await mocked.reap_stale_external_app_relations("conn-1") == 4

    @pytest.mark.asyncio
    async def test_reaper_swallows_failure(self, mocked):
        """Housekeeping must not fail a sync that indexed every record."""
        mocked.client.execute_query.side_effect = RuntimeError("db down")
        assert await mocked.reap_stale_external_app_relations("conn-1") == 0

    @pytest.mark.asyncio
    async def test_reaper_only_touches_flagged_edges(self, mocked):
        """A real app member's membership edge must never be a candidate."""
        mocked.client.execute_query.return_value = [{"reaped_people": 0}]
        await mocked.reap_stale_external_app_relations("conn-1")
        assert "uar.isExternalUser = true" in self._query_of(mocked.client)

    @pytest.mark.asyncio
    async def test_reaper_raises_a_conflict_so_its_caller_runs_it_again(self, mocked, monkeypatch) -> None:
        """A deadlock or lock timeout aborted the transaction: reported as 0 (success) the caller would commit a dead one."""
        mocked.client.execute_query.side_effect = RuntimeError("DeadlockDetected")
        monkeypatch.setattr(mocked, "is_write_conflict", lambda e: True)
        with pytest.raises(RuntimeError):
            await mocked.reap_stale_external_app_relations("conn-1", transaction="t1")

    @pytest.mark.asyncio
    async def test_reaper_locks_each_edge_before_it_reads_the_flag_and_the_grant(self, mocked) -> None:
        mocked.client.execute_query.return_value = [{"reaped_people": 0}]
        await mocked.reap_stale_external_app_relations("conn-1")
        q = self._query_of(mocked.client)
        assert q.index("SET uar.matchLock = true") < q.rindex("WHERE uar.isExternalUser = true\n") < q.index("AS stale")      # the flag read again
        assert "SET uar.isExternalUser" not in q      # the flag itself is never written
        assert q.index("SET principal.matchLock = true") < q.index("WHERE NOT (principal)--()")

    @pytest.mark.asyncio
    async def test_reaper_scopes_person_sweep_to_this_pass(self, mocked):
        """A global orphan sweep would race a Person created moments ago whose first edge
        is not committed yet."""
        mocked.client.execute_query.return_value = [{"reaped_people": 0}]
        await mocked.reap_stale_external_app_relations("conn-1")
        q = self._query_of(mocked.client)
        assert "UNWIND stale_principals AS principal" in q
        assert "MATCH (p:Person)" not in q


class TestEnsureAppMembership:
    """Phase 1 -- create-only membership edges, the primitive both the external-user flow
    and the browse gate depend on."""

    @pytest.fixture
    def mocked(self):
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        p.client = AsyncMock()
        return p

    @pytest.mark.asyncio
    async def test_is_create_only(self, mocked):
        """Never downgrades an existing edge. batch_create_edges cannot be reused here:
        it does `SET r = edge.props`, which would clear a real member's flag on Neo4j
        while Arango's merge kept it -- the two backends would disagree."""
        from app.config.constants.arangodb import CollectionNames

        await mocked.ensure_app_membership(
            "user-1", CollectionNames.USERS.value, "conn-1", is_external=True
        )
        q = mocked.client.execute_query.await_args.args[0]
        assert "ON CREATE SET r = $props" in q
        assert "SET r +=" not in q


    @pytest.mark.asyncio
    @pytest.mark.parametrize("is_external", [True, False])
    async def test_flag_is_written_explicitly(self, mocked, is_external):
        from app.config.constants.arangodb import CollectionNames

        await mocked.ensure_app_membership(
            "user-1", CollectionNames.USERS.value, "conn-1", is_external=is_external
        )
        props = mocked.client.execute_query.await_args.kwargs["parameters"]["props"]
        assert props["isExternalUser"] is is_external

    @pytest.mark.asyncio
    async def test_person_principal_uses_person_label(self, mocked):
        """An external collaborator who is not yet a platform user holds membership as a
        Person, so the label has to follow the collection."""
        from app.config.constants.arangodb import CollectionNames

        await mocked.ensure_app_membership(
            "person-1", CollectionNames.PEOPLE.value, "conn-1", is_external=True
        )
        q = mocked.client.execute_query.await_args.args[0]
        assert "MATCH (principal:Person {id: $principal_id})" in q

    @pytest.mark.asyncio
    async def test_source_user_id_omitted_when_unknown(self, mocked):
        from app.config.constants.arangodb import CollectionNames

        await mocked.ensure_app_membership(
            "person-1", CollectionNames.PEOPLE.value, "conn-1", is_external=True
        )
        props = mocked.client.execute_query.await_args.kwargs["parameters"]["props"]
        assert "sourceUserId" not in props


class TestCreateEdgesIfAbsent:
    """The create-only counterpart of batch_create_edges, for a repair that must not
    replace an edge that is already there."""

    @pytest.fixture
    def mocked(self) -> "Neo4jProvider":
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        p.client = AsyncMock()
        return p

    @pytest.mark.asyncio
    async def test_is_create_only(self, mocked: "Neo4jProvider") -> None:
        edge = {"from_id": "u1", "from_collection": "users", "to_id": "a1", "to_collection": "apps",
                "role": "OWNER", "type": "USER"}
        await mocked.create_edges_if_absent([edge], "permission", transaction="txn-1")
        q = mocked.client.execute_query.await_args.args[0]
        assert "MERGE (from)-[r:PERMISSION]->(to)" in q
        assert "ON CREATE SET r = edge.props" in q
        assert q.count("SET r") == 1, "a bare SET would replace an existing edge"
        rows = mocked.client.execute_query.await_args.kwargs["parameters"]["edges"]
        assert rows == [{"from_key": "u1", "to_key": "a1", "props": {"role": "OWNER", "type": "USER"}}]
        assert mocked.client.execute_query.await_args.kwargs["txn_id"] == "txn-1"

    @pytest.mark.asyncio
    async def test_a_failed_write_is_raised(self, mocked: "Neo4jProvider") -> None:
        mocked.client.execute_query.side_effect = RuntimeError("lock timeout")
        edge = {"from_id": "u1", "from_collection": "users", "to_id": "a1", "to_collection": "apps"}
        with pytest.raises(RuntimeError, match="lock timeout"):
            await mocked.create_edges_if_absent([edge], "permission")

    @pytest.mark.asyncio
    async def test_nothing_to_write_is_no_statement(self, mocked: "Neo4jProvider") -> None:
        await mocked.create_edges_if_absent([], "permission")
        mocked.client.execute_query.assert_not_awaited()


class TestPersonUpsertByEmail:
    """Phase 1 -- email is the Person's business key under D1's uuid4 ids."""

    @pytest.fixture
    def mocked(self):
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        p.client = AsyncMock()
        return p

    @pytest.mark.asyncio
    async def test_returns_surviving_id_not_the_local_uuid(self, mocked):
        """A concurrent sync may have created the node first. Callers must point edges at
        whatever won, or two Person nodes each end up holding half the permissions."""
        from app.models.entities import Person

        mocked.client.execute_query.return_value = [{"id": "winner-id"}]
        person = Person(email="out@x.io")
        assert await mocked.upsert_person_by_email(person) == "winner-id"
        assert person.id != "winner-id"

    @pytest.mark.asyncio
    async def test_merges_on_lowercased_email(self, mocked):
        from app.models.entities import Person

        mocked.client.execute_query.return_value = [{"id": "p1"}]
        await mocked.upsert_person_by_email(Person(email="Mixed@Case.COM"))
        params = mocked.client.execute_query.await_args.kwargs["parameters"]
        assert params["email"] == "mixed@case.com"
        assert params["props"]["email"] == "mixed@case.com"

    @pytest.mark.asyncio
    async def test_never_overwrites_an_existing_person(self, mocked):
        """A Person written by Salesforce carries real names and a phone number; a
        connector that knows only an email must not blank them."""
        from app.models.entities import Person

        mocked.client.execute_query.return_value = [{"id": "p1"}]
        await mocked.upsert_person_by_email(Person(email="out@x.io"))
        q = mocked.client.execute_query.await_args.args[0]
        assert "ON CREATE SET p = $props" in q
        # a match only takes the node's write lock (a flag set and removed again): nothing of the person changes
        assert "ON MATCH SET p.matchLock = true" in q and "REMOVE p.matchLock" in q
        assert "ON MATCH SET p =" not in q and "p +=" not in q

    @pytest.mark.asyncio
    async def test_get_person_by_email_normalises(self, mocked):
        mocked.client.execute_query.return_value = []
        await mocked.get_person_by_email("Mixed@Case.COM", "org-1")
        params = mocked.client.execute_query.await_args.kwargs["parameters"]
        assert params["email"] == "mixed@case.com"
        assert params["org_id"] == "org-1"

    @pytest.mark.asyncio
    async def test_upsert_merges_on_composite_org_and_email(self, mocked):
        """(orgId, email) is the business key, not email alone — the same email may
        legitimately exist once per org."""
        from app.models.entities import Person

        mocked.client.execute_query.return_value = [{"id": "p1"}]
        await mocked.upsert_person_by_email(Person(email="out@x.io", org_id="org-1"))
        params = mocked.client.execute_query.await_args.kwargs["parameters"]
        assert params["org_id"] == "org-1"
        assert params["props"]["orgId"] == "org-1"


class TestAppUserMembershipClearsExternalFlag:
    """Phase 1 -- the self-healing half of the external-user flag."""

    @pytest.fixture
    def mocked(self):
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        p.client = AsyncMock()
        return p

    @pytest.mark.asyncio
    async def test_membership_edge_sets_flag_false_explicitly(self, mocked):
        """A collaborator first seen as external and later added to the workspace must be
        un-flagged, or browse keeps hoisting their records to app level forever.

        The value is written rather than omitted because the two backends disagree about
        omission: Neo4j's batch_create_edges does `SET r = props` (a replace) while
        Arango's does `UPDATE edge` (a merge), so only an explicit False clears the flag
        on both.
        """
        from app.config.constants.arangodb import CollectionNames, Connectors
        from app.models.entities import AppUser

        mocked.get_all_orgs = AsyncMock(return_value=[{"id": "org-1"}])
        mocked.get_document = AsyncMock(return_value={"id": "conn-1"})
        mocked.get_user_by_email = AsyncMock(return_value=MagicMock(id="u1"))
        mocked.batch_upsert_nodes = AsyncMock()
        mocked.migrate_person_to_user = AsyncMock(return_value=None)
        mocked.batch_create_edges = AsyncMock()

        await mocked.batch_upsert_app_users([
            AppUser(
                app_name=Connectors.GOOGLE_DRIVE,
                connector_id="conn-1",
                source_user_id="src-1",
                email="member@corp.com",
                full_name="Member",
            )
        ], org_id="org-1")

        app_edges = [
            c for c in mocked.batch_create_edges.await_args_list
            if c.kwargs.get("collection") == CollectionNames.USER_APP_RELATION.value
        ]
        assert app_edges, "no membership edge written"
        assert app_edges[0].args[0][0]["isExternalUser"] is False


class TestBreadcrumbVisibilityFilter:
    """Phase 8 -- breadcrumbs must not name ancestors the caller cannot open.

    Exercises the pure filter directly with a fixed leaf-first trail, so the cases are
    the graph shapes rather than Cypher/AQL text.
    """

    APP = {"id": "app1", "name": "Drive", "nodeType": "app", "subType": None}
    DRIVE = {"id": "rg1", "name": "Engineering", "nodeType": "recordGroup", "subType": None}
    FOLDER = {"id": "f1", "name": "Specs", "nodeType": "folder", "subType": None}
    LEAF = {"id": "r1", "name": "api.pdf", "nodeType": "record", "subType": "FILE"}

    @pytest.fixture
    def provider(self):
        from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

        p = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
        p.client = AsyncMock()
        return p

    @staticmethod
    def _with_visibility(provider, visible_non_app, visible_apps):
        from app.services.graph_db.interface.graph_db_provider import AccessCheck

        visible = set(visible_non_app) | set(visible_apps)

        async def check_access(user_key, org_id, *, node_ids=(), **_):
            return AccessCheck(node_ids=frozenset(set(node_ids) & visible))

        provider.check_access = AsyncMock(side_effect=check_access)

    # trail is leaf-first; the walk reverses afterwards
    def _trail(self):
        return [dict(self.LEAF), dict(self.FOLDER), dict(self.DRIVE), dict(self.APP)]

    @pytest.mark.asyncio
    async def test_folder_granted_drive_not(self, provider):
        """Browse hoists Specs to app level and shows api.pdf inside it, so the trail is
        App > Specs > api.pdf."""
        self._with_visibility(provider, {"r1", "f1"}, {"app1"})
        out = await provider._filter_visible_breadcrumbs(self._trail(), "u1", "org1")
        assert [s["id"] for s in out] == ["r1", "f1", "app1"]

    @pytest.mark.asyncio
    async def test_only_the_file_granted(self, provider):
        """Browse hoists api.pdf itself, so the trail collapses to App > api.pdf."""
        self._with_visibility(provider, {"r1"}, {"app1"})
        out = await provider._filter_visible_breadcrumbs(self._trail(), "u1", "org1")
        assert [s["id"] for s in out] == ["r1", "app1"]

    @pytest.mark.asyncio
    async def test_drive_member_sees_everything(self, provider):
        self._with_visibility(provider, {"r1", "f1", "rg1"}, {"app1"})
        out = await provider._filter_visible_breadcrumbs(self._trail(), "u1", "org1")
        assert [s["id"] for s in out] == ["r1", "f1", "rg1", "app1"]

    @pytest.mark.asyncio
    async def test_drive_visible_folder_not(self, provider):
        """api.pdf is not hoisted here (its record group is visible), and browse shows it
        under Engineering -- the trail has to agree."""
        self._with_visibility(provider, {"r1", "rg1"}, {"app1"})
        out = await provider._filter_visible_breadcrumbs(self._trail(), "u1", "org1")
        assert [s["id"] for s in out] == ["r1", "rg1", "app1"]

    @pytest.mark.asyncio
    async def test_denied_middle_ancestor_keeps_the_leaf(self, provider):
        """The regression guard against 'simplifying' this into filter_accessible_prefix,
        which breaks at the first denied node and would drop the very node being viewed."""
        self._with_visibility(provider, {"r1", "rg1"}, {"app1"})
        out = await provider._filter_visible_breadcrumbs(self._trail(), "u1", "org1")
        assert out[0]["id"] == "r1", "leaf must survive a denied ancestor"

    @pytest.mark.asyncio
    async def test_invisible_leaf_returns_empty(self, provider):
        """Decision 1: no partial trail for a node the user cannot see at all."""
        self._with_visibility(provider, {"f1", "rg1"}, {"app1"})
        assert await provider._filter_visible_breadcrumbs(self._trail(), "u1", "org1") == []

    @pytest.mark.asyncio
    async def test_denied_app_is_dropped_rest_survives(self, provider):
        """Decision 2: the root App is checked like any other level."""
        self._with_visibility(provider, {"r1", "f1", "rg1"}, set())
        out = await provider._filter_visible_breadcrumbs(self._trail(), "u1", "org1")
        assert [s["id"] for s in out] == ["r1", "f1", "rg1"]

    @pytest.mark.asyncio
    async def test_the_whole_trail_is_decided_by_one_batch_check(self, provider):
        """The batch access check decides every level, the App included (it applies the
        connector gate to an App), for the caller's own key and org."""
        self._with_visibility(provider, {"r1", "f1", "rg1"}, {"app1"})
        await provider._filter_visible_breadcrumbs(self._trail(), "u1", "org1")

        provider.check_access.assert_awaited_once()
        call = provider.check_access.await_args
        assert call.args == ("u1", "org1")
        assert sorted(call.kwargs["node_ids"]) == ["app1", "f1", "r1", "rg1"]

    @pytest.mark.asyncio
    async def test_empty_trail_short_circuits(self, provider):
        provider.check_access = AsyncMock()
        assert await provider._filter_visible_breadcrumbs([], "u1", "org1") == []
        provider.check_access.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_walk_result_is_filtered_and_reversed(self, provider):
        """End-to-end through the public method: the walk is untouched, the filter runs
        on its output, and the caller still gets root-first order."""
        pages = [
            [{"result": {"id": "r1", "name": "api.pdf", "nodeType": "record", "parentId": "f1"}}],
            [{"result": {"id": "f1", "name": "Specs", "nodeType": "folder", "parentId": "app1"}}],
            [{"result": {"id": "app1", "name": "Drive", "nodeType": "app", "parentId": None}}],
        ]
        provider.client.execute_query = AsyncMock(side_effect=pages)
        self._with_visibility(provider, {"r1"}, {"app1"})

        out = await provider.get_knowledge_hub_breadcrumbs("r1", "u1", "org1")
        assert [s["id"] for s in out] == ["app1", "r1"]


class TestCheckConnectorNameExistsExcludesSelf:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "team"])
    async def test_rename_excludes_the_connector_itself(self, neo4j_provider, scope) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider.check_connector_name_exists(
            "apps", "Jira", scope, org_id="org-1", user_id="user-1", exclude_connector_id="c1"
        )

        query = neo4j_provider.client.execute_query.call_args.args[0]
        params = neo4j_provider.client.execute_query.call_args.kwargs["parameters"]
        assert "AND doc.id <> $exclude_id" in query
        assert params["exclude_id"] == "c1"

    @pytest.mark.asyncio
    async def test_create_has_no_exclusion(self, neo4j_provider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])

        await neo4j_provider.check_connector_name_exists("apps", "Jira", "team", org_id="org-1")

        assert "$exclude_id" not in neo4j_provider.client.execute_query.call_args.args[0]


class TestRecordLinksAreOneStatement:
    """With NEO4J_EXPLICIT_TRANSACTIONS off each statement commits on its own, so these must stay one."""

    @pytest.mark.asyncio
    async def test_replace_record_permissions(self, neo4j_provider: Neo4jProvider) -> None:
        edge = {"from_id": "u1", "from_collection": "users", "to_id": "r1", "to_collection": "records",
                "role": "READER"}

        await neo4j_provider.replace_record_permissions("r1", [edge], "g1", inherit=False, transaction="tx")

        neo4j_provider.client.execute_query.assert_awaited_once()
        call = neo4j_provider.client.execute_query.await_args
        query, parameters = call.args[0], call.kwargs["parameters"]
        assert query.index("DELETE old") < query.index("MERGE (from)-[r:PERMISSION]->(to)")
        assert query.index("MERGE (from)-[r:PERMISSION]->(to)") < query.index("-[link:INHERIT_PERMISSIONS]->")
        # Every record group, not only g1.
        assert "(:RecordGroup)\n                DELETE link" in query
        assert "$group_id" not in query
        assert (parameters["to_id"], parameters["record_id"]) == ("r1", "r1")
        assert parameters["edges_0"] == [
            {"from_key": "u1", "to_key": "r1", "props": {"role": "READER"}, "sem": {"role": "READER"}}
        ]
        assert call.kwargs["txn_id"] == "tx"

    @pytest.mark.asyncio
    async def test_replace_record_permissions_without_a_group_leaves_inheritance_alone(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        await neo4j_provider.replace_record_permissions("r1", [], None, inherit=True)

        neo4j_provider.client.execute_query.assert_awaited_once()
        assert "INHERIT_PERMISSIONS" not in neo4j_provider.client.execute_query.await_args.args[0]

    @pytest.mark.asyncio
    async def test_replace_record_permissions_stops_inheriting_without_a_group(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        await neo4j_provider.replace_record_permissions("r1", [], None, inherit=False)

        neo4j_provider.client.execute_query.assert_awaited_once()
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "-[link:INHERIT_PERMISSIONS]->" in query
        assert "DELETE link" in query

    @pytest.mark.asyncio
    async def test_replace_record_permissions_starts_inheriting(self, neo4j_provider: Neo4jProvider) -> None:
        await neo4j_provider.replace_record_permissions("r1", [], "g1", inherit=True)

        call = neo4j_provider.client.execute_query.await_args
        assert "MERGE (record)-[link:INHERIT_PERMISSIONS]->(record_group)" in call.args[0]
        assert "DELETE link" not in call.args[0]
        assert call.kwargs["parameters"]["group_id"] == "g1"

    @pytest.mark.asyncio
    async def test_moving_a_record_between_groups(self, neo4j_provider: Neo4jProvider) -> None:
        await neo4j_provider.link_record_to_group(
            "r1", "new", inherit=True, leaving_group_id="old", transaction="tx"
        )

        neo4j_provider.client.execute_query.assert_awaited_once()
        call = neo4j_provider.client.execute_query.await_args
        query, parameters = call.args[0], call.kwargs["parameters"]
        assert "-[old:BELONGS_TO|INHERIT_PERMISSIONS]->" in query
        assert query.index("DELETE old") < query.index("MERGE (record)-[link:BELONGS_TO]->(record_group)")
        assert "MERGE (record)-[link:INHERIT_PERMISSIONS]->(record_group)" in query
        assert (parameters["record_id"], parameters["group_id"], parameters["leaving_group_id"]) == (
            "r1", "new", "old"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("inherit", "present", "absent"),
        [
            (None, "MERGE (record)-[link:BELONGS_TO]->(record_group)", "[link:INHERIT_PERMISSIONS]"),
            (False, "-[link:INHERIT_PERMISSIONS]->(:RecordGroup {id: $group_id})\n                DELETE link",
             "MERGE (record)-[link:INHERIT_PERMISSIONS]"),
        ],
    )
    async def test_joining_a_group(
        self, neo4j_provider: Neo4jProvider, inherit: bool | None, present: str, absent: str
    ) -> None:
        await neo4j_provider.link_record_to_group("r1", "g1", inherit=inherit)

        neo4j_provider.client.execute_query.assert_awaited_once()
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert present in query
        assert absent not in query
        assert "DELETE old" not in query

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("leaving", "inherit", "returned"),
        [
            ("old", False, "RETURN left_inherits + unlinked AS removed"),
            ("old", True, "RETURN left_inherits AS removed"),
            (None, False, "RETURN unlinked AS removed"),
            (None, None, "RETURN 0 AS removed"),
        ],
    )
    async def test_the_statement_counts_the_inherit_edges_it_removed(
        self, neo4j_provider: Neo4jProvider, leaving: str | None, inherit: bool | None, returned: str
    ) -> None:
        neo4j_provider.client.execute_query.return_value = [{"removed": 1}]

        removed = await neo4j_provider.link_record_to_group("r1", "g1", inherit=inherit, leaving_group_id=leaving)

        assert removed == 1
        neo4j_provider.client.execute_query.assert_awaited_once()
        call = neo4j_provider.client.execute_query.await_args
        assert call.args[0].rstrip().endswith(returned)
        if leaving:
            assert "count(old_inherit) AS left_inherits" in call.args[0]
            assert call.kwargs["parameters"]["inherit_type"] == "INHERIT_PERMISSIONS"

    @pytest.mark.asyncio
    async def test_nothing_to_leave_or_join_runs_nothing(self, neo4j_provider: Neo4jProvider) -> None:
        assert await neo4j_provider.link_record_to_group("r1", None, inherit=True) == 0

        neo4j_provider.client.execute_query.assert_not_awaited()


class TestValidateFolderInKb:
    """A folder in the trash is no place to put something; the caller can still ask about it."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("call", "clause"),
        [
            ({}, "(folder.isDeleted IS NULL OR folder.isDeleted = false OR NOT folder.isDeleted IN [true, false])"),
            ({"visibility": RecordVisibility.DELETED}, "folder.isDeleted = true"),
        ],
        ids=["live-by-default", "in-the-trash"],
    )
    async def test_the_folder_is_matched_by_visibility(
        self, neo4j_provider: Neo4jProvider, call: dict, clause: str
    ) -> None:
        neo4j_provider.client.execute_query.return_value = [{"count": 1}]

        assert await neo4j_provider.validate_folder_in_kb("kb1", "f1", **call) is True

        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert f"AND {clause}" in query

    @pytest.mark.asyncio
    async def test_exists_in_kb_still_counts_a_folder_in_the_trash(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query.return_value = [{"count": 1}]

        assert await neo4j_provider.validate_folder_exists_in_kb("kb1", "f1") is True

        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "isDeleted" not in query

    @pytest.mark.asyncio
    async def test_no_match_or_a_failure_is_false(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query.return_value = [{"count": 0}]
        assert await neo4j_provider.validate_folder_in_kb("kb1", "f1") is False

        neo4j_provider.client.execute_query.side_effect = RuntimeError("down")
        assert await neo4j_provider.validate_folder_in_kb("kb1", "f1") is False


class TestRecordMoveIsOneStatement:
    """A move's record write and its parent edges are checked against each other by the path reads."""

    @staticmethod
    def _folder() -> FileRecord:
        return FileRecord(
            id="r1", org_id="org-1", record_name="Reports", record_type=RecordType.FILE,
            external_record_id="r1", version=0, origin=OriginTypes.UPLOAD,
            connector_name=Connectors.KNOWLEDGE_BASE, connector_id="kb-1", mime_type="application/vnd.folder",
            is_file=False, parent_external_record_id="folder-2",
        )

    @pytest.mark.asyncio
    async def test_under_another_parent(self, neo4j_provider: Neo4jProvider) -> None:
        await neo4j_provider.upsert_record_under_parent(self._folder(), "folder-2", transaction="tx")

        neo4j_provider.client.execute_query.assert_awaited_once()
        call = neo4j_provider.client.execute_query.await_args
        query, parameters = call.args[0], call.kwargs["parameters"]
        steps = [
            # Before any write: a parent that is gone, or in the trash, leaves no row to write for.
            "MATCH (parent:Record {id: $parent_id})",
            # Its write lock before its trash state is read, so a trash still being written is waited for.
            "SET parent.moveLock = true",
            "REMOVE parent.moveLock",
            "WHERE (parent.isDeleted IS NULL OR parent.isDeleted = false OR NOT parent.isDeleted IN [true, false])",
            "trashedExternalRecordId: holder.externalRecordId",
            "MERGE (n:Record {id: rest.id})",
            "MERGE (n)-[e:IS_OF_TYPE]->(t)",
            "OPTIONAL MATCH ()-[old:NODE_RELATION {relationshipType: $parent_child}]->(n)",
            "DELETE old",
            "MERGE (parent)-[link:NODE_RELATION]->(n)",
            # The listing's tree labels follow the new parent edge.
            "SET khNode:KhInherits",
            "RETURN n.id",
        ]
        assert [query.index(step) for step in steps] == sorted(query.index(step) for step in steps)
        assert parameters["rows"][0]["node"]["externalParentId"] == "folder-2"
        assert (parameters["parent_child"], parameters["parent_id"]) == ("PARENT_CHILD", "folder-2")
        assert parameters["parent_edge"]["relationshipType"] == "PARENT_CHILD"
        assert call.kwargs["txn_id"] == "tx"

    @pytest.mark.asyncio
    async def test_to_the_root(self, neo4j_provider: Neo4jProvider) -> None:
        record = self._folder()
        record.parent_external_record_id = None

        await neo4j_provider.upsert_record_under_parent(record, None)

        neo4j_provider.client.execute_query.assert_awaited_once()
        call = neo4j_provider.client.execute_query.await_args
        query = call.args[0]
        assert "DELETE old" in query
        assert "(parent" not in query
        assert "parent_id" not in call.kwargs["parameters"]
        # At the root a KB item hangs off its App, which the PARENT_CHILD delete just took away.
        assert query.index("DELETE old") < query.index("MATCH (kb:App {id: n.connectorId})")
        assert "MERGE (kb)-[link:NODE_RELATION]->(n)" in query

    @pytest.mark.asyncio
    async def test_a_parent_that_is_gone_is_raised(self, neo4j_provider: Neo4jProvider) -> None:
        """Its MATCH comes first, so the statement wrote nothing; answered quietly, the move looked done."""
        neo4j_provider.client.execute_query.return_value = []

        with pytest.raises(MoveDestinationMissing, match="its new parent folder-2 is not in the graph or is in the trash"):
            await neo4j_provider.upsert_record_under_parent(self._folder(), "folder-2")

    @pytest.mark.asyncio
    async def test_a_move_to_the_root_needs_no_parent(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query.return_value = []

        await neo4j_provider.upsert_record_under_parent(self._folder(), None)

    @pytest.mark.asyncio
    async def test_a_failure_is_raised(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query.side_effect = RuntimeError("LockAcquisitionTimeout")

        with pytest.raises(RuntimeError, match="LockAcquisitionTimeout"):
            await neo4j_provider.upsert_record_under_parent(self._folder(), "folder-2")

    @pytest.mark.asyncio
    async def test_the_plain_upsert_touches_no_parent_edge(self, neo4j_provider: Neo4jProvider) -> None:
        await neo4j_provider.batch_upsert_records([self._folder()])

        neo4j_provider.client.execute_query.assert_awaited_once()
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "MERGE (n:Record {id: rest.id})" in query
        assert query.rstrip().endswith("RETURN n.id")
        assert "RECORD_RELATION" not in query
        assert "trashedExternalRecordId" not in query


class TestDeleteParentChildEdgeToRecord:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("rows", "deleted"), [([{"deleted": True}], True), ([{"deleted": False}], False), ([], False)])
    async def test_answers_whether_an_edge_was_deleted(
        self, neo4j_provider: Neo4jProvider, rows: list[dict], deleted: bool
    ) -> None:
        neo4j_provider.client.execute_query.return_value = rows

        assert await neo4j_provider.delete_parent_child_edge_to_record("r1", transaction="tx") is deleted

        call = neo4j_provider.client.execute_query.await_args
        assert call.kwargs == {"parameters": {"record_id": "r1"}, "txn_id": "tx"}

    @pytest.mark.asyncio
    async def test_a_failed_delete_is_raised(self, neo4j_provider: Neo4jProvider) -> None:
        """Answered False, the caller went on to write the new parent edge beside the old one."""
        neo4j_provider.client.execute_query.side_effect = RuntimeError("LockAcquisitionTimeout")

        with pytest.raises(RuntimeError, match="LockAcquisitionTimeout"):
            await neo4j_provider.delete_parent_child_edge_to_record("r1")


class TestPrincipalLookupsCanRaise:
    """None means "no such principal"; a caller that acts on that asks for a failed read to raise."""

    @staticmethod
    def _call(provider: Neo4jProvider, method: str, *, raise_on_error: bool):  # noqa: ANN205
        from app.models.entities import Person

        args = {
            "get_user_by_email": ("a@b.com",),
            "get_person_by_email": ("a@b.com", "org-1"),
            "upsert_person_by_email": (Person(email="a@b.com", org_id="org-1"),),
        }[method]
        scope = {"org_id": "org-1"} if method == "get_user_by_email" else {}
        return getattr(provider, method)(*args, raise_on_error=raise_on_error, **scope)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["get_user_by_email", "get_person_by_email", "upsert_person_by_email"])
    async def test_a_failed_read_raises_when_asked(self, neo4j_provider: Neo4jProvider, method: str) -> None:
        neo4j_provider.client.execute_query.side_effect = RuntimeError("connection lost")

        with pytest.raises(RuntimeError, match="connection lost"):
            await self._call(neo4j_provider, method, raise_on_error=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["get_user_by_email", "get_person_by_email", "upsert_person_by_email"])
    async def test_a_failed_read_is_none_by_default(self, neo4j_provider: Neo4jProvider, method: str) -> None:
        neo4j_provider.client.execute_query.side_effect = RuntimeError("connection lost")

        assert await self._call(neo4j_provider, method, raise_on_error=False) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["get_user_by_email", "get_person_by_email", "upsert_person_by_email"])
    async def test_nothing_found_is_none_even_when_asked_to_raise(
        self, neo4j_provider: Neo4jProvider, method: str
    ) -> None:
        neo4j_provider.client.execute_query.return_value = []

        assert await self._call(neo4j_provider, method, raise_on_error=True) is None


class TestBlockPropertyRoundTrip:
    """Blocks carry dicts and lists of dicts, which Neo4j cannot store; they go
    in as JSON and must come back out as what ArangoDB would return."""

    def test_json_encoded_fields_round_trip(self, neo4j_provider) -> None:
        block = {
            "_key": "b1",
            "pendingEdges": [{"relation": "CALLS", "toName": "notify"}],
            "typeTable": {"conn": "GitLabConnector"},
        }

        stored = neo4j_provider._arango_to_neo4j_node(block, "blocks")
        assert isinstance(stored["pendingEdges"], str)
        assert isinstance(stored["typeTable"], str)

        read_back = neo4j_provider._neo4j_to_arango_node(stored, "blocks")
        assert read_back["pendingEdges"] == block["pendingEdges"]
        assert read_back["typeTable"] == block["typeTable"]
        assert read_back["_key"] == "b1"

    def test_a_list_with_a_dict_anywhere_is_encoded(self, neo4j_provider) -> None:
        stored = neo4j_provider._arango_to_neo4j_node(
            {"_key": "b1", "mixed": ["plain", {"nested": 1}], "nested": [[1], [2]]},
            "blocks",
        )
        assert isinstance(stored["mixed"], str)
        assert isinstance(stored["nested"], str)

    def test_primitive_lists_stay_native(self, neo4j_provider) -> None:
        stored = neo4j_provider._arango_to_neo4j_node(
            {"_key": "b1", "tags": ["a", "b"], "empty": []}, "blocks"
        )
        assert stored["tags"] == ["a", "b"]
        assert stored["empty"] == []

    def test_already_decoded_values_pass_through(self, neo4j_provider) -> None:
        node = {"id": "b1", "pendingEdges": [{"relation": "CALLS"}], "typeTable": {}}
        read_back = neo4j_provider._neo4j_to_arango_node(node, "blocks")
        assert read_back["pendingEdges"] == [{"relation": "CALLS"}]
        assert read_back["typeTable"] == {}

    def test_unparseable_string_is_left_alone(self, neo4j_provider) -> None:
        read_back = neo4j_provider._neo4j_to_arango_node(
            {"id": "b1", "typeTable": "not json"}, "blocks"
        )
        assert read_back["typeTable"] == "not json"

    def test_none_survives_translation_so_the_upsert_can_clear_it(
        self, neo4j_provider
    ) -> None:
        stored = neo4j_provider._arango_to_neo4j_node(
            {"_key": "b1", "pendingEdges": None, "typeTable": None}, "blocks"
        )
        assert stored["pendingEdges"] is None
        assert stored["typeTable"] is None

    @pytest.mark.asyncio
    async def test_upserting_none_clears_a_stale_pending_edge(
        self, neo4j_provider
    ) -> None:
        """`SET n += props` cannot drop an absent key, only a null one.

        A symbol that loses its last cross-file reference must reach Cypher as
        an explicit null, or the edge builder re-resolves the removed edge from
        a `pendingEdges` the upsert never overwrote.
        """
        await neo4j_provider.batch_upsert_nodes(
            [{"id": "b1", "orgId": "org1", "recordId": "r1", "pendingEdges": None}],
            "blocks",
        )

        call = neo4j_provider.client.execute_query.call_args
        assert "SET n += node" in call.args[0]
        node = call.kwargs["parameters"]["nodes"][0]
        assert "pendingEdges" in node and node["pendingEdges"] is None


@pytest.mark.parametrize(("collection", "doc"), [
    ("blocks", {"pendingEdges": [{"to": "x"}], "typeTable": {"c": "Client"}}),
    ("sqlTables", {"name": "t", "foreignKeys": [{"column": "a", "references": "b.id"}]}),
    ("artifacts", {"resultSchema": {"type": "object"}}),
    ("agentTemplates", {"tools": [{"name": "t"}], "memory": {"type": ["chat"]}}),
])
def test_dict_fields_read_back_as_written(neo4j_provider: Neo4jProvider, collection: str, doc: dict) -> None:
    """Neo4j stores these as JSON strings; reads decode them from the same schemas (SC-8)."""
    stored = neo4j_provider._arango_to_neo4j_node({"_key": "k", **doc}, collection)
    assert all(isinstance(stored[k], str) for k in doc if k != "name")
    back = neo4j_provider._neo4j_to_arango_node(stored, collection)
    assert {k: back[k] for k in doc} == doc


def test_a_string_that_looks_like_json_is_left_alone(neo4j_provider: Neo4jProvider) -> None:
    back = neo4j_provider._neo4j_to_arango_node({"id": "k", "comment": '{"a": 1}'}, "sqlTables")
    assert back["comment"] == '{"a": 1}'


def test_a_type_doc_read_without_its_collection_is_decoded_by_record_type(
        neo4j_provider: Neo4jProvider) -> None:
    record = {"_key": "r1", "recordType": RecordType.SQL_TABLE.value}
    type_doc = neo4j_provider._neo4j_to_arango_node(
        neo4j_provider._arango_to_neo4j_node({"_key": "r1", "name": "t", "foreignKeys": [{"c": 1}]},
                                             "sqlTables"), "")
    with patch("app.services.graph_db.neo4j.neo4j_provider.SQLTableRecord.from_arango_record") as build:
        neo4j_provider._create_typed_record_from_neo4j(record, type_doc)
    assert build.call_args.args[0]["foreignKeys"] == [{"c": 1}]


class TestBatchUpsertRecordsIsOneStatementPerType:
    """B2: one statement per record cost ~4 ms each; a batch writes each record type in one."""

    @staticmethod
    def _file(i: int, record_type: RecordType = RecordType.FILE) -> FileRecord:
        return FileRecord(
            id=f"r{i}", org_id="org", record_name=f"f{i}", record_type=record_type,
            external_record_id=f"ext-{i}", version=1, origin=OriginTypes.CONNECTOR,
            connector_name=Connectors.GOOGLE_DRIVE, connector_id="c1", is_file=True,
        )

    @pytest.mark.asyncio
    async def test_records_of_one_type_share_a_statement(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.batch_upsert_records([self._file(i) for i in range(3)])
        neo4j_provider.client.execute_query.assert_awaited_once()
        rows = neo4j_provider.client.execute_query.await_args.kwargs["parameters"]["rows"]
        assert [r["node"]["id"] for r in rows] == ["r0", "r1", "r2"]
        assert all(r["type_node"] for r in rows)

    @pytest.mark.asyncio
    async def test_a_record_releases_only_other_trashed_holders(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.batch_upsert_records([self._file(1), self._file(2)],
                                                  release_trashed_external_ids=True)
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert "holder.id <> node.id" in query


class TestCompareAndSetIndexingStatusLocksBeforeChecking:
    """B3: the status check read before the write lock, so a status the indexer committed
    in between was overwritten and the record sat QUEUED forever."""

    @pytest.mark.asyncio
    async def test_the_write_lock_is_taken_before_the_expected_status_is_read(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"id": "r1"}])
        await neo4j_provider.compare_and_set_indexing_status(["r1"], "NOT_STARTED", "QUEUED")
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert query.index("matchLock") < query.index("n.indexingStatus = $expected")


class TestSyncPointsAreOnePerKey:
    """B3: a read-then-create upsert made two sync points for one key."""

    @pytest.mark.asyncio
    async def test_upsert_is_a_single_merge(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"sp": {}}])
        await neo4j_provider.upsert_sync_point("k1", {"a": 1}, "syncPoints")
        neo4j_provider.client.execute_query.assert_awaited_once()
        assert "MERGE (sp:" in neo4j_provider.client.execute_query.await_args.args[0]

    def test_the_key_is_unique(self, neo4j_provider: Neo4jProvider) -> None:
        assert any("syncPointKey IS UNIQUE" in q for q in neo4j_provider._generate_business_key_constraints())

    @pytest.mark.asyncio
    async def test_a_conditional_update_locks_before_it_checks(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"updated": 1}])
        await neo4j_provider.update_sync_point_if("k1", {"edgeBuildLeaseToken": "t"}, {"a": 1}, "syncPoints")
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert query.index("matchLock") < query.index("WHERE")


class TestGetUserKbPermissionLogging:
    @pytest.mark.asyncio
    async def test_no_role_is_logged_below_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Callers probe non-KB apps through this method, so an empty answer is routine, not a warning."""
        logger_name = "test.neo4j.get_user_kb_permission"
        provider = Neo4jProvider(logger=logging.getLogger(logger_name), config_service=MagicMock())
        provider.client = AsyncMock()
        provider.client.execute_query.return_value = []

        with caplog.at_level(logging.DEBUG, logger=logger_name), bind(OrgContext("org-1", None, "job", "job:t", "t")):
            assert await provider.get_user_kb_permission("app-1", "u1", org_id="org-1") is None

        assert any("No permission found" in r.getMessage() for r in caplog.records)
        assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


class TestRecordsByStatusField:
    @pytest.mark.asyncio
    async def test_selects_on_the_named_status_field(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        await neo4j_provider.get_records_by_status("org-1", "conn-1", ["FAILED"], status_field="extractionStatus")
        query = neo4j_provider.client.execute_query.call_args[0][0]
        assert "r.extractionStatus IN $status_filters" in query
        assert "r.indexingStatus IN $status_filters" not in query

    @pytest.mark.asyncio
    async def test_a_field_that_is_not_a_record_status_never_reaches_the_query(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[])
        with pytest.raises(ValueError, match="not a record status field"):
            await neo4j_provider.get_records_by_status("org-1", "conn-1", ["FAILED"], status_field="x} RETURN 1 //")
        neo4j_provider.client.execute_query.assert_not_awaited()


class TestStartupDedupeTouchesOnlyCodeEdgeBuildSyncPoints:
    """A boot deleted all but the newest sync point of every duplicated key, for every connector."""

    @staticmethod
    def _mock_client(provider: Neo4jProvider, duplicate_keys_left: int) -> None:
        async def run(query, parameters=None, **_) -> list[dict]:
            if "DETACH DELETE extra" in query:
                return []
            if "RETURN count(key) AS keys" in query:
                return [{"keys": duplicate_keys_left}]
            return []
        provider.client.execute_query = AsyncMock(side_effect=run)
        provider.heal_taxonomy_alias_nodes = AsyncMock()
        provider._initialize_departments = AsyncMock()

    @pytest.mark.asyncio
    async def test_the_delete_is_scoped_to_code_edge_build_keys(self, neo4j_provider: Neo4jProvider) -> None:
        neo4j_provider.client.execute_query = AsyncMock(return_value=[{"key": "rg1/code-edge-build", "removed": 2}])
        assert await neo4j_provider._remove_duplicate_sync_points() == 2
        call = neo4j_provider.client.execute_query.await_args
        assert "sp.syncPointKey ENDS WITH $suffix" in call.args[0]
        assert call.args[1] == {"suffix": "/code-edge-build"}

    @pytest.mark.asyncio
    async def test_other_connectors_duplicates_skip_the_constraint_instead(
        self, neo4j_provider: Neo4jProvider
    ) -> None:
        self._mock_client(neo4j_provider, duplicate_keys_left=1)
        assert await neo4j_provider.ensure_schema()
        queries = [c.args[0] for c in neo4j_provider.client.execute_query.await_args_list]
        deletes = [q for q in queries if "DETACH DELETE" in q]
        assert len(deletes) == 1 and "ENDS WITH $suffix" in deletes[0]
        assert not any("syncpoint_key_unique" in q for q in queries)

    @pytest.mark.asyncio
    async def test_without_other_duplicates_the_constraint_is_created(self, neo4j_provider: Neo4jProvider) -> None:
        self._mock_client(neo4j_provider, duplicate_keys_left=0)
        assert await neo4j_provider.ensure_schema()
        queries = [c.args[0] for c in neo4j_provider.client.execute_query.await_args_list]
        assert any("syncpoint_key_unique" in q for q in queries)


class TestReplaceEdgesToStatementShape:
    """The properties of the diffed replace statement that the live tests rely on."""

    @staticmethod
    def _edge(user: str, role: str = "READER", **extra: object) -> dict:
        return {"from_id": user, "from_collection": "users", "to_id": "g1", "to_collection": "groups",
                "role": role, "type": "USER", "createdAtTimestamp": 1, "updatedAtTimestamp": 2, **extra}

    def _build(self, provider: Neo4jProvider, edges: list[dict]) -> tuple[str, dict]:
        return provider._replace_edges_to_cypher("g1", "groups", edges, "permission")

    def test_semantic_props_exclude_timestamps_and_nulls(self, neo4j_provider: Neo4jProvider) -> None:
        _, params = self._build(neo4j_provider, [self._edge("u1", extra=None, other="x")])
        row = params["edges_0"][0]
        assert row["sem"] == {"role": "READER", "type": "USER", "other": "x"}
        assert row["props"]["createdAtTimestamp"] == 1
        assert params["time_keys"] == ["createdAtTimestamp", "updatedAtTimestamp"]

    def test_keep_lists_each_member_once_by_label_and_id(self, neo4j_provider: Neo4jProvider) -> None:
        edges = [self._edge("u1"), self._edge("u1", "WRITER"), self._edge("u2")]
        edges.append({**self._edge("x"), "from_collection": "groups"})
        _, params = self._build(neo4j_provider, edges)
        assert sorted(params["keep"]) == ["Group|x", "User|u1", "User|u2"]

    def test_an_edge_into_another_node_of_the_label_keeps_no_old_edge_into_the_target(
        self, neo4j_provider: Neo4jProvider,
    ) -> None:
        """A source whose only supplied edge goes to g2 must lose its old edge into g1, as the interface replaces."""
        edges = [self._edge("u1"), {**self._edge("u2"), "to_id": "g2"}, {**self._edge("u1"), "to_id": "g2"}]
        _, params = self._build(neo4j_provider, edges)
        assert params["keep"] == ["User|u1"]
        assert sorted((r["from_key"], r["to_key"]) for r in params["edges_0"]) == [("u1", "g1"), ("u1", "g2"), ("u2", "g2")]

    def test_duplicate_member_last_row_wins(self, neo4j_provider: Neo4jProvider) -> None:
        _, params = self._build(neo4j_provider, [self._edge("u1"), self._edge("u1", "OWNER")])
        users = [r for r in params["edges_0"] if r["from_key"] == "u1"]
        assert [r["props"]["role"] for r in users] == ["OWNER"]

    def test_empty_list_keeps_nothing(self, neo4j_provider: Neo4jProvider) -> None:
        statement, params = self._build(neo4j_provider, [])
        assert params["keep"] == []
        assert "DELETE old" in statement
        assert statement.rstrip().endswith("WITH count(*) AS _")

    def test_shape_rules(self, neo4j_provider: Neo4jProvider) -> None:
        statement, _ = self._build(neo4j_provider, [self._edge("u1")])
        # The target and every member, old and new, are locked in one order before the old edges are
        # scanned: a target locked first could wait on a member another replace holds while it waits
        # for this target.
        lock = statement.index("ORDER BY elementId(member)")
        assert statement.index("OPTIONAL MATCH (member:Group {id: $to_id})") < lock
        assert lock < statement.index("OPTIONAL MATCH (source)")
        assert "matchLock" in statement
        # Each step folds back to one row; no top-level UNWIND; no collect over old edges.
        assert statement.count("WITH count(*) AS locked") == 1
        assert statement.count("WITH count(*) AS _") == 1
        assert "collect(" not in statement.lower()
        first_unwind = statement.index("UNWIND")
        assert statement.rindex("CALL {", 0, first_unwind) < first_unwind  # inside a subquery
        # No RETURN but the lock subquery's own: the caller appends the statement's.
        assert statement.count("RETURN") == statement.count("RETURN member")
        assert "IN $keep" in statement

    @pytest.mark.asyncio
    async def test_record_permissions_appends_after_the_replace(self, neo4j_provider: Neo4jProvider) -> None:
        await neo4j_provider.replace_record_permissions("r1", [self._edge("u1")], "g1", inherit=True)
        query = neo4j_provider.client.execute_query.await_args.args[0]
        assert query.index("IN $keep") < query.index("MERGE (record)-[link:INHERIT_PERMISSIONS]")
        assert query.rstrip().endswith("RETURN count(*) AS done")
