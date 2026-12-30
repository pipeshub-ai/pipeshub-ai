"""Connector delete across the graph providers: a failure after deleting started reports
``partial`` (so the connector stays DELETING), and a DELETING connector is out of the gate."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.common.app_visibility import (
    aql_app_not_deleting,
    cypher_app_not_deleting,
    sql_app_not_deleting,
)
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.graph_db.postgres.permissions import _GATE_SQL

_COLLECTED = {
    "record_keys": ["r1"],
    "record_group_keys": ["rg1"],
    "role_keys": [],
    "group_keys": [],
    "virtual_record_ids": [],
}


def _neo4j() -> Neo4jProvider:
    provider = Neo4jProvider(logger=MagicMock(), config_service=MagicMock())
    provider.client = AsyncMock(execute_query=AsyncMock(return_value=[]))
    provider.get_document = AsyncMock(return_value={"id": "c1", "type": "WEB"})
    provider.collect_connector_entities = AsyncMock(return_value=dict(_COLLECTED))
    provider._get_all_edge_collections = AsyncMock(return_value=[])
    provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
    provider._collect_connector_taxonomy_targets = AsyncMock(return_value=([], True))
    provider._stash_connector_delete_handles = AsyncMock(return_value=(["rg1"], None))
    provider._read_notes = AsyncMock(return_value=[])
    provider._write_notes = AsyncMock()
    provider.delete_blocks_by_connector_id = AsyncMock(return_value=0)
    provider.rollback_transaction = AsyncMock()
    return provider


def _arango() -> ArangoHTTPProvider:
    provider = ArangoHTTPProvider(MagicMock(), MagicMock())
    provider.http_client = AsyncMock(execute_aql=AsyncMock(return_value=[]))
    provider._read_notes = AsyncMock(return_value=[])
    provider._write_notes = AsyncMock()
    provider.get_document = AsyncMock(return_value={"_key": "c1", "type": "WEB"})
    provider.collect_connector_entities = AsyncMock(return_value=dict(_COLLECTED))
    provider._get_all_edge_collections = AsyncMock(return_value=["permission"])
    provider._node_edge_collections = AsyncMock(return_value=[])
    provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
    provider._collect_connector_taxonomy_targets = AsyncMock(return_value=([], True))
    provider._delete_edges_by_connector_id = AsyncMock(return_value=(3, []))
    provider.remove_authenticated_as = AsyncMock()
    provider.rollback_transaction = AsyncMock()
    return provider


class TestNeo4jPartialDelete:
    @pytest.mark.asyncio
    async def test_delete_failure_after_blocks_reports_partial(self) -> None:
        provider = _neo4j()
        provider.begin_transaction = AsyncMock(side_effect=RuntimeError("server gone"))

        result = await provider.delete_connector_instance("c1", "org1")

        provider.delete_blocks_by_connector_id.assert_any_await("c1")
        assert result["success"] is False
        assert result["partial"] is True

    @pytest.mark.asyncio
    async def test_delete_failure_in_blocks_reports_partial(self) -> None:
        provider = _neo4j()
        provider.delete_blocks_by_connector_id = AsyncMock(side_effect=RuntimeError("memory limit"))

        result = await provider.delete_connector_instance("c1", "org1")

        assert result == {"success": False, "partial": True, "error_class": "internal", "error": "Failed to delete connector instance: memory limit"}

    @pytest.mark.asyncio
    async def test_delete_failure_before_blocks_not_partial(self) -> None:
        provider = _neo4j()
        provider._write_notes = AsyncMock(side_effect=RuntimeError("note refused"))

        result = await provider.delete_connector_instance("c1", "org1")

        provider.delete_blocks_by_connector_id.assert_not_awaited()
        assert result["success"] is False
        assert result["partial"] is False

    @pytest.mark.asyncio
    async def test_delete_with_caller_txn_never_partial(self) -> None:
        provider = _neo4j()
        provider.delete_blocks_by_connector_id = AsyncMock(side_effect=RuntimeError("boom"))

        result = await provider.delete_connector_instance("c1", "org1", transaction="caller-txn")

        assert result["success"] is False
        assert result["partial"] is False

    @pytest.mark.asyncio
    async def test_missing_connector_is_not_partial(self) -> None:
        provider = _neo4j()
        provider.get_document = AsyncMock(return_value=None)

        result = await provider.delete_connector_instance("c1", "org1")

        assert result["success"] is False
        assert not result.get("partial")


class TestArangoPartialDelete:
    @pytest.mark.asyncio
    async def test_delete_failure_after_edge_phase_reports_partial(self) -> None:
        provider = _arango()
        provider.delete_blocks_by_connector_id = AsyncMock(side_effect=[0, RuntimeError("arango gone")])

        result = await provider.delete_connector_instance("c1", "org1")

        provider._delete_edges_by_connector_id.assert_awaited_once()
        assert result["success"] is False
        assert result["partial"] is True

    @pytest.mark.asyncio
    async def test_edges_are_not_rolled_back_by_a_caller_txn(self) -> None:
        provider = _arango()
        provider._delete_isoftype_targets_from_collected = AsyncMock(side_effect=RuntimeError("txn aborted"))

        result = await provider.delete_connector_instance("c1", "org1", transaction="caller-txn")

        assert result["success"] is False
        assert result["partial"] is True

    @pytest.mark.asyncio
    async def test_delete_failure_before_edge_phase_not_partial(self) -> None:
        provider = _arango()
        provider._write_notes = AsyncMock(side_effect=RuntimeError("note refused"))
        provider.delete_blocks_by_connector_id = AsyncMock()

        result = await provider.delete_connector_instance("c1", "org1")

        provider.delete_blocks_by_connector_id.assert_not_awaited()
        provider._delete_edges_by_connector_id.assert_not_awaited()
        assert result["success"] is False
        assert result["partial"] is False


class TestAnEarlierCallMayHaveDeletedSomething:
    """A retry that fails before it deletes anything must not say that the connector is whole: it would be put back in half."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
    async def test_a_retry_that_fails_at_its_first_step_is_partial(self, make) -> None:
        provider = make()
        provider._read_notes = AsyncMock(return_value=[{"id": "n1", "kind": "started", "ids": []}])
        provider.delete_blocks_by_connector_id = AsyncMock(side_effect=RuntimeError("refused"))

        result = await provider.delete_connector_instance("c1", "org1")

        provider._write_notes.assert_not_awaited()
        assert (result["success"], result["partial"]) == (False, True) and "refused" in result["error"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
    async def test_a_read_that_fails_after_the_steps_is_partial(self, make) -> None:
        provider = make()
        provider._collect_isoftype_targets = AsyncMock(return_value=([], False))

        result = await provider.delete_connector_instance("c1", "org1")

        assert (result["success"], result["partial"]) == (False, True) and "isOfType" in result["error"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("make", [_neo4j, _arango], ids=["neo4j", "arango"])
    async def test_a_store_that_cannot_say_is_partial(self, make) -> None:
        for step in ("get_document", "_read_notes"):
            provider = make()
            setattr(provider, step, AsyncMock(side_effect=ConnectionError("store away")))

            result = await provider.delete_connector_instance("c1", "org1")

            assert (result["success"], result["partial"]) == (False, True) and "store away" in result["error"], step


class TestGateExcludesDeletingApps:
    def test_neo4j_gate_excludes_deleting_apps(self) -> None:
        cypher = Neo4jProvider._kh_gate_cypher()
        assert cypher_app_not_deleting("gatedApp") in cypher
        assert cypher_app_not_deleting("kh_linkedApp") in cypher

    def test_arango_gate_excludes_deleting_apps(self) -> None:
        aql = ArangoHTTPProvider._kh_gate_aql()
        assert aql_app_not_deleting("linked") in aql
        assert aql_app_not_deleting("gated") in aql

    def test_access_gate_filters_deleting(self) -> None:
        # The gate is one statement: its gated apps (``ga``) leave out a connector being deleted.
        gated = _GATE_SQL[_GATE_SQL.index("ga AS MATERIALIZED"):_GATE_SQL.index("SELECT 'grantee'")]
        assert sql_app_not_deleting("a") in gated


class TestNameCheckIgnoresDeletingApps:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "team"])
    async def test_neo4j_name_check_ignores_deleting(self, scope: str) -> None:
        provider = _neo4j()
        provider.client.execute_query = AsyncMock(return_value=[])

        assert await provider.check_connector_name_exists("apps", " Same ", scope, org_id="org1", user_id="u1") is False

        query = provider.client.execute_query.await_args.args[0]
        params = provider.client.execute_query.await_args.kwargs["parameters"]
        assert cypher_app_not_deleting("doc") in query
        assert params["normalized_name"] == "same"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "team"])
    async def test_arango_name_check_ignores_deleting(self, scope: str) -> None:
        provider = _arango()
        provider.execute_query = AsyncMock(return_value=["c2"])

        assert await provider.check_connector_name_exists("apps", "Same", scope, org_id="org1", user_id="u1") is True

        query = provider.execute_query.await_args.args[0]
        assert f"FILTER {aql_app_not_deleting('doc')}" in query

    @pytest.mark.asyncio
    async def test_postgres_name_check_ignores_deleting(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import app.services.graph_db.postgres.identity as identity
        monkeypatch.setattr(identity, "current_org_id", lambda: "org1")
        provider = MagicMock(_mine=MagicMock(return_value=True), _id_rows=AsyncMock(return_value=[]))

        assert await identity.IdentityMixin.check_connector_name_exists(provider, "apps", "Same", "team", org_id="org1") is False

        sql, _, _ = provider._id_rows.await_args.args
        assert sql_app_not_deleting("n") in sql


def test_the_python_form_of_app_deleting() -> None:
    from app.services.graph_db.common.app_visibility import is_app_deleting
    from app.services.graph_db.entity_index_queries import APP_STATUS_DELETING

    assert is_app_deleting({"status": APP_STATUS_DELETING})
    assert not is_app_deleting({"status": "READY"}) and not is_app_deleting({}) and not is_app_deleting(None)
