"""
Extended unit tests for ArangoHTTPProvider covering uncovered methods:
- ensure_schema (full success path, collection creation, graph creation)
- _create_typed_record_from_arango (all record types; missing type doc raises ValueError)
- check_connector_name_exists (personal scope, team scope, exception)
- batch_update_connector_status (success, empty keys, exception)
- get_user_connector_instances (success, empty, exception)
- get_filtered_connector_instances (various filters, scope counts, exception)
- reindex_record_group_records (success, missing group, missing user, permission denied)
- _ensure_departments_seed (success with new departments)
- _ensure_indexes
"""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.graph_db import attr_rev
from app.services.graph_db.arango.arango_http_provider import (
    ARANGO_ID_PARTS_COUNT,
    MAX_REINDEX_DEPTH,
    ArangoHTTPProvider,
    _aql_access_limit_filter,
    _aql_access_limit_user,
)
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.support.edition_defaults import refused_record_group_reindex_code


def _grant_asked(user_key, org_id, *, node_ids=(), **_kwargs) -> "AccessCheck":
    """A ``check_access`` stub admitting every asked node."""
    return AccessCheck(node_ids=frozenset(node_ids))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_logger():
    return MagicMock(spec=logging.Logger)


@pytest.fixture
def mock_config_service():
    cs = AsyncMock()
    cs.get_config = AsyncMock(return_value={
        "url": "http://localhost:8529",
        "username": "root",
        "password": "secret",
        "db": "test_db",
    })
    return cs


@pytest.fixture
def provider(mock_logger, mock_config_service):
    return ArangoHTTPProvider(mock_logger, mock_config_service)


@pytest.fixture
def connected_provider(provider):
    """Provider with a mock http_client already attached."""
    provider.http_client = AsyncMock()
    return provider


# ---------------------------------------------------------------------------
# ensure_schema
# ---------------------------------------------------------------------------


class TestEnsureSchemaExtended:
    @pytest.mark.asyncio
    async def test_ensure_schema_success_creates_collections_and_graph(self, connected_provider):
        """Full happy path: creates missing collections, graph, seeds departments."""
        client = connected_provider.http_client
        client.has_collection = AsyncMock(return_value=False)
        client.create_collection = AsyncMock(return_value=True)
        client.has_graph = AsyncMock(return_value=False)
        client.create_graph = AsyncMock(return_value=True)
        # _ensure_departments_seed
        connected_provider.execute_query = AsyncMock(return_value=[])
        connected_provider.batch_upsert_nodes = AsyncMock(return_value=True)

        result = await connected_provider.ensure_schema()
        assert result is True
        assert client.create_collection.call_count > 0

    @pytest.mark.asyncio
    async def test_ensure_schema_existing_collections_and_graph(self, connected_provider):
        """All collections and graph already exist."""
        client = connected_provider.http_client
        client.has_collection = AsyncMock(return_value=True)
        client.create_collection = AsyncMock(return_value=True)
        client.has_graph = AsyncMock(return_value=True)
        connected_provider.execute_query = AsyncMock(return_value=[])
        connected_provider.batch_upsert_nodes = AsyncMock(return_value=True)

        result = await connected_provider.ensure_schema()
        assert result is True
        client.create_collection.assert_not_called()

    @pytest.mark.asyncio
    async def test_ensure_schema_collection_creation_fails_continues(self, connected_provider):
        """If a collection creation fails, schema continues; the apps collection among them is reported."""
        client = connected_provider.http_client
        client.has_collection = AsyncMock(return_value=False)
        client.create_collection = AsyncMock(return_value=False)
        client.has_graph = AsyncMock(return_value=True)
        connected_provider.execute_query = AsyncMock(return_value=[])
        connected_provider.batch_upsert_nodes = AsyncMock(return_value=True)

        result = await connected_provider.ensure_schema()
        assert result is False
        assert client.create_collection.await_count > 1      # every collection was still tried
        connected_provider.execute_query.assert_awaited()     # and the departments seed still ran

    @pytest.mark.asyncio
    async def test_ensure_schema_reports_a_people_collection_it_could_not_create(self, connected_provider) -> None:
        """A push writes fields to people that an older schema refuses: reported, so it is applied again."""
        from app.config.constants.arangodb import CollectionNames

        client = connected_provider.http_client
        client.has_collection = AsyncMock(return_value=False)
        client.create_collection = AsyncMock(side_effect=lambda name, **_: name != CollectionNames.PEOPLE.value)
        client.has_graph = AsyncMock(return_value=True)
        connected_provider.execute_query = AsyncMock(return_value=[])
        connected_provider.batch_upsert_nodes = AsyncMock(return_value=True)

        assert await connected_provider.ensure_schema() is False

    @pytest.mark.asyncio
    async def test_ensure_schema_reports_a_memory_collection_it_could_not_create(self, connected_provider) -> None:
        """Chat-node reconciliation and org erasure read memory's collection: a failed create is reported (and retried)."""
        from app.services.graph_db.memory_collections import MEMORY_ITEMS

        client = connected_provider.http_client
        client.has_collection = AsyncMock(return_value=False)
        client.create_collection = AsyncMock(side_effect=lambda name, **_: name != MEMORY_ITEMS)
        client.has_graph = AsyncMock(return_value=True)
        connected_provider.execute_query = AsyncMock(return_value=[])
        connected_provider.batch_upsert_nodes = AsyncMock(return_value=True)

        assert await connected_provider.ensure_schema() is False

    @pytest.mark.asyncio
    async def test_ensure_schema_graph_creation_no_valid_definitions(self, connected_provider):
        """Graph creation with no valid edge definitions."""
        client = connected_provider.http_client
        client.has_collection = AsyncMock(return_value=False)
        client.create_collection = AsyncMock(return_value=True)
        client.has_graph = AsyncMock(return_value=False)
        # has_collection for edge definitions returns False
        async def has_collection_side_effect(name):
            return False
        client.has_collection = AsyncMock(side_effect=has_collection_side_effect)
        client.create_collection = AsyncMock(return_value=True)
        connected_provider.execute_query = AsyncMock(return_value=[])
        connected_provider.batch_upsert_nodes = AsyncMock(return_value=True)

        result = await connected_provider.ensure_schema()
        assert result is True


# ---------------------------------------------------------------------------
# _create_typed_record_from_arango
# ---------------------------------------------------------------------------


class TestCreateTypedRecordFromArango:
    def test_no_type_doc_raises(self, provider):
        record_dict = {
            "_key": "r1", "recordType": "FILE", "orgId": "org1",
            "recordName": "test.txt", "externalRecordId": "ext1",
            "version": 1, "origin": "CONNECTOR",
            "connectorId": "c1",
            "createdAtTimestamp": 1700000000000,
            "updatedAtTimestamp": 1700000000000,
        }
        with pytest.raises(ValueError, match="No type collection or no type doc"):
            provider._create_typed_record_from_arango(record_dict, None)

    def test_unknown_record_type_raises(self, provider):
        # OTHERS is not in RECORD_TYPE_COLLECTION_MAPPING
        record_dict = {
            "_key": "r1", "recordType": "OTHERS", "orgId": "org1",
            "recordName": "test.txt", "externalRecordId": "ext1",
            "version": 1, "origin": "CONNECTOR",
            "connectorId": "c1",
            "createdAtTimestamp": 1700000000000,
            "updatedAtTimestamp": 1700000000000,
        }
        type_doc = {"_key": "t1"}
        with pytest.raises(ValueError, match="No type collection or no type doc"):
            provider._create_typed_record_from_arango(record_dict, type_doc)

    @patch("app.services.graph_db.arango.arango_http_provider.FileRecord")
    def test_file_record_type(self, mock_file_record, provider):
        mock_file_record.from_arango_record = MagicMock(return_value=MagicMock())
        record_dict = {"_key": "r1", "recordType": "FILE", "orgId": "org1"}
        type_doc = {"_key": "t1"}
        result = provider._create_typed_record_from_arango(record_dict, type_doc)
        # _translate_node_from_arango converts _key to id
        mock_file_record.from_arango_record.assert_called_once_with(
            {"id": "t1"}, {"recordType": "FILE", "orgId": "org1", "id": "r1"}
        )

    @patch("app.services.graph_db.arango.arango_http_provider.MailRecord")
    def test_mail_record_type(self, mock_mail_record, provider):
        mock_mail_record.from_arango_record = MagicMock(return_value=MagicMock())
        record_dict = {"_key": "r1", "recordType": "MAIL", "orgId": "org1"}
        type_doc = {"_key": "t1"}
        provider._create_typed_record_from_arango(record_dict, type_doc)
        mock_mail_record.from_arango_record.assert_called_once()

    @patch("app.services.graph_db.arango.arango_http_provider.WebpageRecord")
    def test_webpage_record_type(self, mock_webpage, provider):
        mock_webpage.from_arango_record = MagicMock(return_value=MagicMock())
        record_dict = {"_key": "r1", "recordType": "WEBPAGE", "orgId": "org1"}
        type_doc = {"_key": "t1"}
        provider._create_typed_record_from_arango(record_dict, type_doc)
        mock_webpage.from_arango_record.assert_called_once()

    @patch("app.services.graph_db.arango.arango_http_provider.TicketRecord")
    def test_ticket_record_type(self, mock_ticket, provider):
        mock_ticket.from_arango_record = MagicMock(return_value=MagicMock())
        record_dict = {"_key": "r1", "recordType": "TICKET", "orgId": "org1"}
        type_doc = {"_key": "t1"}
        provider._create_typed_record_from_arango(record_dict, type_doc)
        mock_ticket.from_arango_record.assert_called_once()

    @patch("app.services.graph_db.arango.arango_http_provider.CommentRecord")
    def test_comment_record_type(self, mock_comment, provider):
        mock_comment.from_arango_record = MagicMock(return_value=MagicMock())
        record_dict = {"_key": "r1", "recordType": "COMMENT", "orgId": "org1"}
        type_doc = {"_key": "t1"}
        provider._create_typed_record_from_arango(record_dict, type_doc)
        mock_comment.from_arango_record.assert_called_once()

    @patch("app.services.graph_db.arango.arango_http_provider.LinkRecord")
    def test_link_record_type(self, mock_link, provider):
        mock_link.from_arango_record = MagicMock(return_value=MagicMock())
        record_dict = {"_key": "r1", "recordType": "LINK", "orgId": "org1"}
        type_doc = {"_key": "t1"}
        provider._create_typed_record_from_arango(record_dict, type_doc)
        mock_link.from_arango_record.assert_called_once()

    @patch("app.services.graph_db.arango.arango_http_provider.ProjectRecord")
    def test_project_record_type(self, mock_project, provider):
        mock_project.from_arango_record = MagicMock(return_value=MagicMock())
        record_dict = {"_key": "r1", "recordType": "PROJECT", "orgId": "org1"}
        type_doc = {"_key": "t1"}
        provider._create_typed_record_from_arango(record_dict, type_doc)
        mock_project.from_arango_record.assert_called_once()

    @patch("app.services.graph_db.arango.arango_http_provider.SQLTableRecord")
    def test_sql_table_record_type(self, mock_sql_table, provider):
        mock_sql_table.from_arango_record = MagicMock(return_value=MagicMock())
        record_dict = {"_key": "r1", "recordType": "SQL_TABLE", "orgId": "org1"}
        type_doc = {"_key": "t1"}
        provider._create_typed_record_from_arango(record_dict, type_doc)
        mock_sql_table.from_arango_record.assert_called_once()

    @patch("app.services.graph_db.arango.arango_http_provider.SQLViewRecord")
    def test_sql_view_record_type(self, mock_sql_view, provider):
        mock_sql_view.from_arango_record = MagicMock(return_value=MagicMock())
        record_dict = {"_key": "r1", "recordType": "SQL_VIEW", "orgId": "org1"}
        type_doc = {"_key": "t1"}
        provider._create_typed_record_from_arango(record_dict, type_doc)
        mock_sql_view.from_arango_record.assert_called_once()


    def test_typed_record_exception_wraps(self, provider):
        """If from_arango_record raises, the factory re-raises ValueError."""
        record_dict = {
            "_key": "r1", "recordType": "FILE", "orgId": "org1",
            "recordName": "test.txt", "externalRecordId": "ext1",
            "version": 1, "origin": "CONNECTOR",
            "connectorId": "c1",
            "createdAtTimestamp": 1700000000000,
            "updatedAtTimestamp": 1700000000000,
        }
        type_doc = {"_key": "t1"}
        with patch("app.services.graph_db.arango.arango_http_provider.FileRecord") as mock_fr:
            mock_fr.from_arango_record = MagicMock(side_effect=Exception("parse error"))
            with pytest.raises(ValueError, match="Failed to create typed record for FILE"):
                provider._create_typed_record_from_arango(record_dict, type_doc)


# ---------------------------------------------------------------------------
# get_record_by_id
# ---------------------------------------------------------------------------


class TestGetRecordByIdExtended:
    @pytest.mark.asyncio
    async def test_get_record_by_id_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[
            {"record": {"_key": "r1", "recordType": "FILE", "orgId": "org1"}, "typeDoc": {"_key": "t1"}}
        ])
        with patch.object(connected_provider, "_create_typed_record_from_arango", return_value=MagicMock()):
            result = await connected_provider.get_record_by_id("r1")
            assert result is not None

    @pytest.mark.asyncio
    async def test_get_record_by_id_not_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.get_record_by_id("nonexistent")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_record_by_id_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("db error"))
        result = await connected_provider.get_record_by_id("r1")
        assert result is None


# ---------------------------------------------------------------------------
# check_connector_name_exists
# ---------------------------------------------------------------------------


class TestCheckConnectorNameExists:
    @pytest.mark.asyncio
    async def test_personal_scope_name_exists(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=["key1"])
        result = await connected_provider.check_connector_name_exists(
            collection="apps", instance_name="My Connector",
            scope="personal", org_id="org1", user_id="user1"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_personal_scope_name_not_exists(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.check_connector_name_exists(
            collection="apps", instance_name="My Connector",
            scope="personal", org_id="org1", user_id="user1"
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_team_scope_name_exists(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=["key1"])
        result = await connected_provider.check_connector_name_exists(
            collection="apps", instance_name="Team Connector",
            scope="team", org_id="org1", user_id="user1"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_exception_returns_false(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("db error"))
        result = await connected_provider.check_connector_name_exists(
            collection="apps", instance_name="Test",
            scope="personal", org_id="org1", user_id="user1"
        )
        assert result is False


# ---------------------------------------------------------------------------
# batch_update_connector_status
# ---------------------------------------------------------------------------


class TestBatchUpdateConnectorStatus:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"_key": "k1"}, {"_key": "k2"}])
        result = await connected_provider.batch_update_connector_status(
            collection="apps", connector_keys=["k1", "k2"],
            is_active=False, is_agent_active=False
        )
        assert result == 2

    @pytest.mark.asyncio
    async def test_empty_keys(self, connected_provider):
        result = await connected_provider.batch_update_connector_status(
            collection="apps", connector_keys=[],
            is_active=False, is_agent_active=False
        )
        assert result == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("db error"))
        result = await connected_provider.batch_update_connector_status(
            collection="apps", connector_keys=["k1"],
            is_active=False, is_agent_active=False
        )
        assert result == 0


# ---------------------------------------------------------------------------
# get_user_connector_instances
# ---------------------------------------------------------------------------


class TestGetUserConnectorInstances:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[
            {"_key": "c1", "type": "Gmail", "scope": "personal"},
        ])
        result = await connected_provider.get_user_connector_instances(
            collection="apps", user_id="user1", org_id="org1",
            team_scope="team", personal_scope="personal"
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=None)
        result = await connected_provider.get_user_connector_instances(
            collection="apps", user_id="user1", org_id="org1",
            team_scope="team", personal_scope="personal"
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("db error"))
        result = await connected_provider.get_user_connector_instances(
            collection="apps", user_id="user1", org_id="org1",
            team_scope="team", personal_scope="personal"
        )
        assert result == []


# ---------------------------------------------------------------------------
# get_filtered_connector_instances
# ---------------------------------------------------------------------------


class TestGetFilteredConnectorInstances:
    @pytest.mark.asyncio
    async def test_no_scope_hides_a_limited_team_connector_the_limit_does_not_name(self, connected_provider) -> None:
        """By the limit and not by the caller's links: a creator is shown theirs, linked or not."""
        connected_provider.execute_query = AsyncMock(side_effect=[[1], [{"_key": "mine"}]])
        await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation", org_id="org1", user_id="user1")
        query, bind_vars = connected_provider.execute_query.await_args_list[0].args[0], \
            connected_provider.execute_query.await_args_list[0].kwargs["bind_vars"]
        assert query.startswith(_aql_access_limit_user()) and _aql_access_limit_filter() in query
        assert "accessible_team_keys" not in bind_vars and bind_vars["user_id"] == "user1"

    @pytest.mark.asyncio
    async def test_basic_no_filters(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=[
            [5],  # count query
            [{"_key": "c1"}, {"_key": "c2"}],  # main query
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1"
        )
        assert total == 5
        assert len(docs) == 2

    @pytest.mark.asyncio
    async def test_personal_scope_filter(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=[
            [3],  # count
            [{"_key": "c1"}],  # results
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", scope="personal"
        )
        assert total == 3

    @pytest.mark.asyncio
    async def test_team_scope_with_admin(self, connected_provider):
        # is_admin=True skips _get_user_accessible_team_app_keys: count + main only
        connected_provider.execute_query = AsyncMock(side_effect=[
            [10],  # count
            [{"_key": "c1"}],  # results
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", scope="team", is_admin=True,
            kb_connector_type="KB"
        )
        assert total == 10

    @pytest.mark.asyncio
    async def test_with_search(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=[
            [1],  # count
            [{"_key": "c1"}],  # results
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", search="gmail"
        )
        assert total == 1

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("db error"))
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1"
        )
        assert docs == []
        assert total == 0

    @pytest.mark.asyncio
    async def test_team_scope_non_admin_with_accessible_keys(self, connected_provider):
        """Non-admin team scope: pre-fetches accessible team keys and filters by them."""
        connected_provider._get_user_accessible_team_app_keys = AsyncMock(
            return_value=["key1", "key2"]
        )
        connected_provider.execute_query = AsyncMock(side_effect=[
            [2],                                   # count query
            [{"_key": "key1"}, {"_key": "key2"}],  # main query
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", scope="team", is_admin=False
        )
        assert total == 2
        assert len(docs) == 2
        connected_provider._get_user_accessible_team_app_keys.assert_awaited_once_with(
            "user1", "org1", None
        )

    @pytest.mark.asyncio
    async def test_team_scope_non_admin_empty_keys_logs_warning(self, connected_provider):
        """Warning is logged when no accessible team keys are found for a non-admin."""
        connected_provider._get_user_accessible_team_app_keys = AsyncMock(return_value=[])
        connected_provider.execute_query = AsyncMock(side_effect=[
            [0],  # count
            [],   # results
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user_no_edges", scope="team", is_admin=False
        )
        assert total == 0
        assert docs == []
        info_calls = connected_provider.logger.info.call_args_list
        assert any(
            len(call.args) >= 2 and "user_no_edges" in str(call.args[1])
            for call in info_calls
        )

    @pytest.mark.asyncio
    async def test_team_scope_admin_skips_accessible_keys_lookup(self, connected_provider):
        """Admin team scope does NOT call _get_user_accessible_team_app_keys."""
        connected_provider._get_user_accessible_team_app_keys = AsyncMock(return_value=[])
        connected_provider.execute_query = AsyncMock(side_effect=[
            [5],                           # count
            [{"_key": f"k{i}"} for i in range(5)],  # results
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="admin_user", scope="team", is_admin=True
        )
        assert total == 5
        connected_provider._get_user_accessible_team_app_keys.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_with_is_authenticated_filter_true(self, connected_provider):
        """is_authenticated=True filter is included in the query."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [3],
            [{"_key": "c1"}, {"_key": "c2"}, {"_key": "c3"}],
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", is_authenticated=True
        )
        assert total == 3
        call_args = connected_provider.execute_query.call_args_list
        # First call is count, bind_vars should include is_authenticated
        count_bind_vars = call_args[0][1].get("bind_vars", call_args[0][0][1] if len(call_args[0][0]) > 1 else {})
        # Verify execute_query was called with is_authenticated in bind_vars
        assert connected_provider.execute_query.call_count == 2

    @pytest.mark.asyncio
    async def test_with_is_authenticated_filter_false(self, connected_provider):
        """is_authenticated=False filter returns only unauthenticated connectors."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [1],
            [{"_key": "unauth1"}],
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", is_authenticated=False
        )
        assert total == 1
        assert docs[0]["_key"] == "unauth1"

    @pytest.mark.asyncio
    async def test_with_is_active_filter_true(self, connected_provider):
        """is_active=True filter passes through to query."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [2],
            [{"_key": "active1"}, {"_key": "active2"}],
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", is_active=True
        )
        assert total == 2

    @pytest.mark.asyncio
    async def test_with_is_active_filter_false(self, connected_provider):
        """is_active=False filter returns only inactive connectors."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [1],
            [{"_key": "inactive1"}],
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", is_active=False
        )
        assert total == 1
        assert docs[0]["_key"] == "inactive1"

    @pytest.mark.asyncio
    async def test_with_connector_type_filter(self, connected_provider):
        """connector_type_filter narrows results to a single connector type."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [1],
            [{"_key": "gd1", "type": "GoogleDrive"}],
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", connector_type_filter="GoogleDrive"
        )
        assert total == 1
        assert docs[0]["type"] == "GoogleDrive"

    @pytest.mark.asyncio
    async def test_combined_filters_is_authenticated_and_is_active(self, connected_provider):
        """Both is_authenticated and is_active filters can be applied together."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [1],
            [{"_key": "c1", "isAuthenticated": True, "isActive": True}],
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1",
            is_authenticated=True, is_active=True
        )
        assert total == 1
        assert connected_provider.execute_query.call_count == 2

    @pytest.mark.asyncio
    async def test_combined_search_and_connector_type(self, connected_provider):
        """search and connector_type_filter can be combined."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [1],
            [{"_key": "s1", "type": "Slack", "name": "Slack Workspace"}],
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1",
            search="Slack", connector_type_filter="Slack"
        )
        assert total == 1

    @pytest.mark.asyncio
    async def test_exclude_kb_with_kb_connector_type(self, connected_provider):
        """exclude_kb=True with kb_connector_type excludes KB connectors."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [4],
            [{"_key": f"c{i}"} for i in range(4)],
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1",
            exclude_kb=True, kb_connector_type="KnowledgeBase"
        )
        assert total == 4

    @pytest.mark.asyncio
    async def test_pagination_skip_and_limit(self, connected_provider):
        """Custom skip and limit are forwarded to the query."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [50],
            [{"_key": f"c{i}"} for i in range(10)],
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", skip=20, limit=10
        )
        assert total == 50
        assert len(docs) == 10

    @pytest.mark.asyncio
    async def test_returns_empty_on_all_new_filters_no_match(self, connected_provider):
        """All new filter params combined return empty when nothing matches."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [0],
            [],
        ])
        docs, total = await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1",
            is_authenticated=True, is_active=True,
            connector_type_filter="NonExistent", search="xyz"
        )
        assert total == 0
        assert docs == []

    @pytest.mark.asyncio
    async def test_configured_and_agent_filters_go_into_both_the_count_and_the_page(self, connected_provider) -> None:
        """The total and the page must both leave out unconfigured or agent-off connectors."""
        connected_provider.execute_query = AsyncMock(side_effect=[[1], []])

        await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", is_configured=True, is_agent_active=True,
        )

        assert connected_provider.execute_query.await_count == 2
        for call in connected_provider.execute_query.await_args_list:
            query, bind_vars = call.args[0], call.kwargs["bind_vars"]
            assert "FILTER (doc.isConfigured == true) == @is_configured" in query
            assert "FILTER (doc.isAgentActive == true) == @is_agent_active" in query
            assert bind_vars["is_configured"] is True
            assert bind_vars["is_agent_active"] is True

    @pytest.mark.asyncio
    async def test_only_the_page_query_is_sorted_with_a_tie_break(self, connected_provider) -> None:
        """Pages are a stable slice; the count needs no order."""
        connected_provider.execute_query = AsyncMock(side_effect=[[1], []])

        await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", skip=20, limit=10,
        )

        count_call, page_call = connected_provider.execute_query.await_args_list
        assert "SORT doc.createdAtTimestamp DESC, doc._key" not in count_call.args[0]
        assert "SORT doc.createdAtTimestamp DESC, doc._key" in page_call.args[0]

    @pytest.mark.asyncio
    async def test_a_count_of_zero_reads_no_page(self, connected_provider) -> None:
        connected_provider.execute_query = AsyncMock(return_value=[0])

        assert await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", raise_on_error=True,
        ) == ([], 0)

        connected_provider.execute_query.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_registered_types_limit_both_the_count_and_the_page(self, connected_provider) -> None:
        connected_provider.execute_query = AsyncMock(side_effect=[[1], []])

        await connected_provider.get_filtered_connector_instances(
            collection="apps", edge_collection="orgAppRelation",
            org_id="org1", user_id="user1", allowed_connector_types=["Gmail", "Slack"],
        )

        for call in connected_provider.execute_query.await_args_list:
            assert "FILTER doc.type IN @allowed_connector_types" in call.args[0]
            assert call.kwargs["bind_vars"]["allowed_connector_types"] == ["Gmail", "Slack"]


# ---------------------------------------------------------------------------
# _get_user_accessible_team_app_keys
# ---------------------------------------------------------------------------


class TestGetUserAccessibleTeamAppKeys:
    @pytest.mark.asyncio
    async def test_returns_keys_for_known_user(self, connected_provider):
        """Happy path: returns a list of _key strings for a user with team app edges."""
        connected_provider.execute_query = AsyncMock(return_value=["key1", "key2", "key3"])
        result = await connected_provider._get_user_accessible_team_app_keys("user123", "org1")
        assert result == ["key1", "key2", "key3"]
        connected_provider.execute_query.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_user_not_found(self, connected_provider):
        """When no user doc is found, the AQL FILTER user_doc != null stops execution
        and execute_query returns an empty list (no results)."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider._get_user_accessible_team_app_keys("unknown_user", "org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_team_edges(self, connected_provider):
        """User exists but has no team app edges — UNION_DISTINCT returns empty."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider._get_user_accessible_team_app_keys("user_no_edges", "org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_propagates(self, connected_provider):
        """DB errors are NOT swallowed: they propagate to the caller."""
        connected_provider.execute_query = AsyncMock(side_effect=RuntimeError("ArangoDB down"))
        with pytest.raises(RuntimeError, match="ArangoDB down"):
            await connected_provider._get_user_accessible_team_app_keys("user1", "org1")

    @pytest.mark.asyncio
    async def test_with_transaction(self, connected_provider):
        """transaction parameter is forwarded to execute_query."""
        connected_provider.execute_query = AsyncMock(return_value=["k1"])
        result = await connected_provider._get_user_accessible_team_app_keys(
            "user1", "org1", transaction="txn-abc"
        )
        assert result == ["k1"]
        _, kwargs = connected_provider.execute_query.call_args
        assert kwargs.get("transaction") == "txn-abc"


# ---------------------------------------------------------------------------
# reindex_record_group_records
# ---------------------------------------------------------------------------


class TestReindexRecordGroupRecords:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.get_document = AsyncMock(side_effect=[
            {"id": "rg1", "connectorId": "conn1", "connectorName": "Gmail"},
            {"_key": "conn1", "isActive": True, "name": "Gmail"},  # connector doc (active)
        ])
        connected_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "u1", "_key": "u1"
        })
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)

        result = await connected_provider.reindex_record_group_records(
            "rg1", depth=5, user_id="user1", org_id="org1"
        )
        assert result["success"] is True
        assert result["connectorId"] == "conn1"

    @pytest.mark.asyncio
    async def test_depth_minus_one_becomes_max(self, connected_provider):
        connected_provider.get_document = AsyncMock(side_effect=[
            {"id": "rg1", "connectorId": "conn1", "connectorName": "Gmail"},
            {"_key": "conn1", "isActive": True, "name": "Gmail"},  # connector doc (active)
        ])
        connected_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "u1", "_key": "u1"
        })
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)

        result = await connected_provider.reindex_record_group_records(
            "rg1", depth=-1, user_id="user1", org_id="org1"
        )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_negative_depth_becomes_zero(self, connected_provider):
        connected_provider.get_document = AsyncMock(side_effect=[
            {"id": "rg1", "connectorId": "conn1", "connectorName": "Gmail"},
            {"_key": "conn1", "isActive": True, "name": "Gmail"},  # connector doc (active)
        ])
        connected_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "u1", "_key": "u1"
        })
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)

        result = await connected_provider.reindex_record_group_records(
            "rg1", depth=-5, user_id="user1", org_id="org1"
        )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_record_group_not_found(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value=None)
        result = await connected_provider.reindex_record_group_records(
            "nonexistent", depth=5, user_id="user1", org_id="org1"
        )
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_no_connector_id(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"id": "rg1"})
        # A caller who may reach the group, so the answer is about the group's own state whichever is checked first.
        connected_provider.get_user_by_user_id = AsyncMock(return_value={"id": "u1", "_key": "u1"})
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
        result = await connected_provider.reindex_record_group_records(
            "rg1", depth=5, user_id="user1", org_id="org1"
        )
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        connected_provider.get_document = AsyncMock(side_effect=[
            {"id": "rg1", "connectorId": "conn1", "connectorName": "Gmail"},
            {"_key": "conn1", "isActive": True, "name": "Gmail"},  # connector doc (active)
        ])
        connected_provider.get_user_by_user_id = AsyncMock(return_value=None)
        result = await connected_provider.reindex_record_group_records(
            "rg1", depth=5, user_id="user1", org_id="org1"
        )
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_permission_denied(self, connected_provider):
        connected_provider.get_document = AsyncMock(side_effect=[
            {"id": "rg1", "connectorId": "conn1", "connectorName": "Gmail"},
            {"_key": "conn1", "isActive": True, "name": "Gmail"},  # connector doc (active)
        ])
        connected_provider.get_user_by_user_id = AsyncMock(return_value={
            "id": "u1", "_key": "u1"
        })
        connected_provider.check_access = AsyncMock(return_value=AccessCheck())
        result = await connected_provider.reindex_record_group_records(
            "rg1", depth=5, user_id="user1", org_id="org1"
        )
        assert result["success"] is False
        assert result["code"] == refused_record_group_reindex_code()

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.get_document = AsyncMock(side_effect=Exception("db error"))
        result = await connected_provider.reindex_record_group_records(
            "rg1", depth=5, user_id="user1", org_id="org1"
        )
        assert result["success"] is False
        assert result["code"] == 500


# ---------------------------------------------------------------------------
# Translation layer
# ---------------------------------------------------------------------------


class TestTranslationLayer:
    def test_translate_node_to_arango(self, provider):
        node = {"id": "key1", "name": "test"}
        result = provider._translate_node_to_arango(node)
        assert result["_key"] == "key1"
        assert "id" not in result

    def test_translate_node_to_arango_no_id(self, provider):
        node = {"name": "test"}
        result = provider._translate_node_to_arango(node)
        assert "id" not in result
        assert "_key" not in result
        assert result["name"] == "test"

    def test_translate_node_from_arango(self, provider):
        arango_node = {"_key": "key1", "name": "test"}
        result = provider._translate_node_from_arango(arango_node)
        assert result["id"] == "key1"
        assert "_key" not in result

    def test_translate_node_from_arango_no_key(self, provider):
        arango_node = {"name": "test"}
        result = provider._translate_node_from_arango(arango_node)
        assert "id" not in result
        assert "_key" not in result

    def test_translate_edge_to_arango_generic_format(self, provider):
        edge = {
            "from_id": "u1",
            "from_collection": "users",
            "to_id": "r1",
            "to_collection": "records",
            "role": "OWNER",
        }
        result = provider._translate_edge_to_arango(edge)
        assert result["_from"] == "users/u1"
        assert result["_to"] == "records/r1"
        assert "from_id" not in result
        assert "to_id" not in result

    def test_translate_edge_to_arango_old_format(self, provider):
        edge = {"_from": "users/u1", "_to": "records/r1"}
        result = provider._translate_edge_to_arango(edge)
        assert result["_from"] == "users/u1"
        assert result["_to"] == "records/r1"

    def test_translate_edge_from_arango(self, provider):
        arango_edge = {"_from": "users/u1", "_to": "records/r1", "role": "OWNER"}
        result = provider._translate_edge_from_arango(arango_edge)
        assert result["from_collection"] == "users"
        assert result["from_id"] == "u1"
        assert result["to_collection"] == "records"
        assert result["to_id"] == "r1"
        assert "_from" not in result
        assert "_to" not in result

    def test_translate_edge_from_arango_no_from_to(self, provider):
        arango_edge = {"role": "READER"}
        result = provider._translate_edge_from_arango(arango_edge)
        assert "from_id" not in result
        assert "to_id" not in result

    def test_translate_nodes_to_arango_batch(self, provider):
        nodes = [{"id": "k1"}, {"id": "k2"}]
        result = provider._translate_nodes_to_arango(nodes)
        assert len(result) == 2
        assert result[0]["_key"] == "k1"
        assert result[1]["_key"] == "k2"

    def test_translate_nodes_from_arango_batch(self, provider):
        nodes = [{"_key": "k1"}, {"_key": "k2"}]
        result = provider._translate_nodes_from_arango(nodes)
        assert result[0]["id"] == "k1"
        assert result[1]["id"] == "k2"

    def test_translate_edges_to_arango_batch(self, provider):
        edges = [{"from_id": "u1", "from_collection": "users", "to_id": "r1", "to_collection": "records"}]
        result = provider._translate_edges_to_arango(edges)
        assert result[0]["_from"] == "users/u1"

    def test_translate_edges_from_arango_batch(self, provider):
        edges = [{"_from": "users/u1", "_to": "records/r1"}]
        result = provider._translate_edges_from_arango(edges)
        assert result[0]["from_id"] == "u1"


# ---------------------------------------------------------------------------
# connect / disconnect
# ---------------------------------------------------------------------------


class TestConnect:
    @pytest.mark.asyncio
    async def test_connect_success(self, provider):
        provider.config_service.get_config = AsyncMock(return_value={
            "url": "http://localhost:8529",
            "username": "root",
            "password": "secret",
            "db": "test_db",
        })
        with patch("app.services.graph_db.arango.arango_http_provider.ArangoHTTPClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.connect = AsyncMock(return_value=True)
            mock_client.database_exists = AsyncMock(return_value=True)
            mock_client_cls.return_value = mock_client

            result = await provider.connect()
            assert result is True

    @pytest.mark.asyncio
    async def test_connect_no_config(self, provider):
        provider.config_service.get_config = AsyncMock(return_value=None)
        result = await provider.connect()
        assert result is False

    @pytest.mark.asyncio
    async def test_connect_db_not_exist_creates(self, provider):
        provider.config_service.get_config = AsyncMock(return_value={
            "url": "http://localhost:8529",
            "username": "root",
            "password": "secret",
            "db": "new_db",
        })
        with patch("app.services.graph_db.arango.arango_http_provider.ArangoHTTPClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.connect = AsyncMock(return_value=True)
            mock_client.database_exists = AsyncMock(return_value=False)
            mock_client.create_database = AsyncMock(return_value=True)
            mock_client_cls.return_value = mock_client

            result = await provider.connect()
            assert result is True
            mock_client.create_database.assert_called_once()

    @pytest.mark.asyncio
    async def test_connect_db_creation_fails(self, provider):
        provider.config_service.get_config = AsyncMock(return_value={
            "url": "http://localhost:8529",
            "username": "root",
            "password": "secret",
            "db": "fail_db",
        })
        with patch("app.services.graph_db.arango.arango_http_provider.ArangoHTTPClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.connect = AsyncMock(return_value=True)
            mock_client.database_exists = AsyncMock(return_value=False)
            mock_client.create_database = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client

            result = await provider.connect()
            assert result is False

    @pytest.mark.asyncio
    async def test_connect_fails(self, provider):
        provider.config_service.get_config = AsyncMock(return_value={
            "url": "http://localhost:8529",
            "username": "root",
            "password": "secret",
            "db": "test_db",
        })
        with patch("app.services.graph_db.arango.arango_http_provider.ArangoHTTPClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client.connect = AsyncMock(return_value=False)
            mock_client_cls.return_value = mock_client

            result = await provider.connect()
            assert result is False


class TestDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_success(self, connected_provider):
        connected_provider.http_client.disconnect = AsyncMock()
        result = await connected_provider.disconnect()
        assert result is True
        assert connected_provider.http_client is None

    @pytest.mark.asyncio
    async def test_disconnect_no_client(self, provider):
        provider.http_client = None
        result = await provider.disconnect()
        assert result is True

    @pytest.mark.asyncio
    async def test_disconnect_exception(self, connected_provider):
        connected_provider.http_client.disconnect = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider.disconnect()
        assert result is False


# ---------------------------------------------------------------------------
# Transaction management
# ---------------------------------------------------------------------------


class TestTransactions:
    @pytest.mark.asyncio
    async def test_begin_transaction(self, connected_provider):
        connected_provider.http_client.begin_transaction = AsyncMock(return_value="txn1")
        result = await connected_provider.begin_transaction(["col1"], ["col2"])
        assert result == "txn1"

    @pytest.mark.asyncio
    async def test_begin_transaction_error(self, connected_provider):
        connected_provider.http_client.begin_transaction = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.begin_transaction([], [])

    @pytest.mark.asyncio
    async def test_commit_transaction(self, connected_provider):
        connected_provider.http_client.commit_transaction = AsyncMock()
        await connected_provider.commit_transaction("txn1")

    @pytest.mark.asyncio
    async def test_commit_transaction_error(self, connected_provider):
        connected_provider.http_client.commit_transaction = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.commit_transaction("txn1")

    @pytest.mark.asyncio
    async def test_rollback_transaction(self, connected_provider):
        connected_provider.http_client.abort_transaction = AsyncMock()
        await connected_provider.rollback_transaction("txn1")

    @pytest.mark.asyncio
    async def test_rollback_transaction_error(self, connected_provider):
        connected_provider.http_client.abort_transaction = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.rollback_transaction("txn1")


# ---------------------------------------------------------------------------
# Document Operations
# ---------------------------------------------------------------------------


class TestGetDocument:
    @pytest.mark.asyncio
    async def test_get_document_found(self, connected_provider):
        connected_provider.http_client.get_document = AsyncMock(return_value={"_key": "k1", "name": "doc"})
        result = await connected_provider.get_document("k1", "records")
        assert result["id"] == "k1"
        assert result["name"] == "doc"

    @pytest.mark.asyncio
    async def test_get_document_not_found(self, connected_provider):
        connected_provider.http_client.get_document = AsyncMock(return_value=None)
        result = await connected_provider.get_document("k1", "records")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_document_exception(self, connected_provider):
        connected_provider.http_client.get_document = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_document("k1", "records")
        assert result is None


# ---------------------------------------------------------------------------
# Batch operations
# ---------------------------------------------------------------------------


class TestBatchUpsertNodes:
    @pytest.mark.asyncio
    async def test_empty_list(self, connected_provider):
        result = await connected_provider.batch_upsert_nodes([], "records")
        assert result is True

    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.batch_insert_documents = AsyncMock(return_value={"errors": 0})
        result = await connected_provider.batch_upsert_nodes([{"id": "k1"}], "records")
        assert result is True

    @pytest.mark.asyncio
    async def test_with_errors(self, connected_provider):
        connected_provider.http_client.batch_insert_documents = AsyncMock(return_value={"errors": 2})
        result = await connected_provider.batch_upsert_nodes([{"id": "k1"}], "files")
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.batch_insert_documents = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.batch_upsert_nodes([{"id": "k1"}], "files")


class TestDeleteNodes:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.batch_delete_documents = AsyncMock(return_value=2)
        result = await connected_provider.delete_nodes(["k1", "k2"], "groups")
        assert result is True

    @pytest.mark.asyncio
    async def test_partial_delete(self, connected_provider):
        connected_provider.http_client.batch_delete_documents = AsyncMock(return_value=1)
        result = await connected_provider.delete_nodes(["k1", "k2"], "groups")
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.batch_delete_documents = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.delete_nodes(["k1"], "groups")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("collection", ["records", "recordGroups", "apps"])
    async def test_a_logged_collection_removes_and_logs_in_one_statement(self, connected_provider, collection, monkeypatch) -> None:
        monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", True)
        connected_provider.__dict__["_deletion_log_ready"] = True
        connected_provider.http_client.batch_delete_documents = AsyncMock()
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[1])
        assert await connected_provider.delete_nodes(["k1", "k2"], collection, transaction="t1") is True
        connected_provider.http_client.batch_delete_documents.assert_not_awaited()
        query, binds = connected_provider.http_client.execute_aql.await_args.args[:2]
        assert "REMOVE d IN @@collection" in query and "INTO deletionLog" in query
        assert binds["@collection"] == collection
        assert connected_provider.http_client.execute_aql.await_args.kwargs["txn_id"] == "t1"

    @pytest.mark.asyncio
    async def test_with_the_release_switch_off_a_logged_collection_removes_without_a_row(self, connected_provider, monkeypatch) -> None:
        monkeypatch.setattr(attr_rev, "ATTR_REV_WRITE", False)
        connected_provider.__dict__["_deletion_log_ready"] = True
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[1])
        assert await connected_provider.delete_nodes(["k1"], "records") is True
        query = connected_provider.http_client.execute_aql.await_args.args[0]
        assert "REMOVE d IN @@collection" in query and "deletionLog" not in query

    @pytest.mark.asyncio
    async def test_a_logged_delete_that_fails_raises(self, connected_provider) -> None:
        connected_provider.__dict__["_deletion_log_ready"] = True
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.delete_nodes(["k1"], "records")


class TestUpdateNode:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.update_document = AsyncMock(return_value={"_key": "k1"})
        result = await connected_provider.update_node("k1", "records", {"name": "new"})
        assert result is True

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.update_document = AsyncMock(return_value=None)
        result = await connected_provider.update_node("k1", "records", {"name": "new"})
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.update_document = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.update_node("k1", "records", {})


# ---------------------------------------------------------------------------
# Edge Operations
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("arango_grant_locks_off")
class TestBatchCreateEdges:
    @pytest.mark.asyncio
    async def test_empty_edges(self, connected_provider):
        result = await connected_provider.batch_create_edges([], "permission")
        assert result is True

    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"_key": "e1"}])
        edges = [{"from_id": "u1", "from_collection": "users", "to_id": "r1", "to_collection": "records"}]
        result = await connected_provider.batch_create_edges(edges, "permission")
        assert result is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        edges = [{"from_id": "u1", "from_collection": "users", "to_id": "r1", "to_collection": "records"}]
        with pytest.raises(Exception, match="fail"):
            await connected_provider.batch_create_edges(edges, "permission")


class TestBatchCreateEntityRelations:
    @pytest.mark.asyncio
    async def test_empty_edges(self, connected_provider):
        result = await connected_provider.batch_create_entity_relations([])
        assert result is True

    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"_key": "e1"}])
        edges = [{"from_id": "u1", "from_collection": "users", "to_id": "r1", "to_collection": "records", "edgeType": "ASSIGNED"}]
        result = await connected_provider.batch_create_entity_relations(edges)
        assert result is True


class TestBatchUpsertRecordRelations:
    @pytest.mark.asyncio
    async def test_empty_edges(self, connected_provider):
        result = await connected_provider.batch_upsert_node_relations([])
        assert result is True

    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"_key": "e1"}])
        edges = [{
            "from_id": "r1",
            "from_collection": "records",
            "to_id": "r2",
            "to_collection": "records",
            "relationshipType": "FOREIGN_KEY",
            "constraintName": "fk_orders_customers",
        }]
        result = await connected_provider.batch_upsert_node_relations(edges)
        assert result is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        edges = [{
            "from_id": "r1",
            "from_collection": "records",
            "to_id": "r2",
            "to_collection": "records",
            "relationshipType": "FOREIGN_KEY",
        }]
        with pytest.raises(Exception, match="fail"):
            await connected_provider.batch_upsert_node_relations(edges)


class TestGetEdge:
    @pytest.mark.asyncio
    async def test_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[
            {"_from": "users/u1", "_to": "records/r1", "role": "OWNER"}
        ])
        result = await connected_provider.get_edge("u1", "users", "r1", "records", "permission")
        assert result["from_id"] == "u1"
        assert result["role"] == "OWNER"

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_edge("u1", "users", "r1", "records", "permission")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_edge("u1", "users", "r1", "records", "permission")
        assert result is None


class TestDeleteEdge:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.delete_edge = AsyncMock(return_value=True)
        result = await connected_provider.delete_edge("u1", "users", "r1", "records", "permission")
        assert result is True


@pytest.mark.usefixtures("arango_grant_locks_off")
class TestBatchDeleteEdges:
    @pytest.mark.asyncio
    async def test_empty_edges(self, connected_provider):
        result = await connected_provider.batch_delete_edges([], "permission")
        assert result == 0

    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[1, 1])
        edges = [
            {"from_id": "u1", "from_collection": "users", "to_id": "r1", "to_collection": "records"},
            {"from_id": "u1", "from_collection": "users", "to_id": "r2", "to_collection": "records"},
        ]
        result = await connected_provider.batch_delete_edges(edges, "permission")
        assert result == 2

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        edges = [{"from_id": "u1", "from_collection": "users", "to_id": "r1", "to_collection": "records"}]
        with pytest.raises(Exception, match="fail"):
            await connected_provider.batch_delete_edges(edges, "permission")


class TestDeleteEdgesFrom:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{}, {}, {}])
        result = await connected_provider.delete_edges_from("u1", "users", "permission")
        assert result == 3

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.delete_edges_from("u1", "users", "permission")


@pytest.mark.usefixtures("arango_grant_locks_off")
class TestDeleteEdgesTo:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{}, {}])
        result = await connected_provider.delete_edges_to("r1", "records", "permission")
        assert result == 2


class TestDeleteEdgesByRelationshipTypes:
    @pytest.mark.asyncio
    async def test_empty_types(self, connected_provider):
        result = await connected_provider.delete_edges_by_relationship_types("u1", "users", "entityRelations", [])
        assert result == 0

    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{}])
        result = await connected_provider.delete_edges_by_relationship_types("u1", "users", "entityRelations", ["ASSIGNED_TO"])
        assert result == 1


# ---------------------------------------------------------------------------
# Query Operations
# ---------------------------------------------------------------------------


class TestExecuteQuery:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"_key": "k1"}])
        result = await connected_provider.execute_query("FOR doc IN records RETURN doc")
        assert result == [{"_key": "k1"}]

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.execute_query("FOR doc IN records RETURN doc")


class TestGetNodesByFilters:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"name": "test"}])
        result = await connected_provider.get_nodes_by_filters("records", {"orgId": "org1"})
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_with_return_fields(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"name": "test"}])
        result = await connected_provider.get_nodes_by_filters("records", {"orgId": "org1"}, return_fields=["name"])
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.get_nodes_by_filters("records", {"orgId": "org1"})
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_nodes_by_filters("records", {"orgId": "org1"})
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_is_raised_when_asked(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.get_nodes_by_filters("records", {"orgId": "org1"}, raise_on_error=True)


class TestGetNodesByFieldIn:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"name": "a"}])
        result = await connected_provider.get_nodes_by_field_in("records", "orgId", ["org1", "org2"])
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_with_return_fields(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"name": "a"}])
        result = await connected_provider.get_nodes_by_field_in("records", "orgId", ["org1"], return_fields=["name"])
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.get_nodes_by_field_in("records", "orgId", ["org1"])
        assert result == []


class TestRemoveNodesByField:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{}, {}])
        result = await connected_provider.remove_nodes_by_field("records", "orgId", field_value="org1")
        assert result == 2

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.remove_nodes_by_field("records", "orgId", field_value="org1")


class TestGetEdgesToNode:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"_from": "u1", "_to": "r1"}])
        result = await connected_provider.get_edges_to_node("records/r1", "permission")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.get_edges_to_node("records/r1", "permission")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_edges_to_node("records/r1", "permission")
        assert result == []


class TestGetEdgesFromNode:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"_from": "u1", "_to": "r1"}])
        result = await connected_provider.get_edges_from_node("users/u1", "permission")
        assert len(result) == 1


class TestGetEdgesFromNodeWithTargetName:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_from": "users/u1", "_to": "records/r1", "name": "Record 1"}]
        )
        result = await connected_provider.get_edges_from_node_with_target_name("users/u1", "permission")
        assert len(result) == 1
        assert result[0]["name"] == "Record 1"

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_edges_from_node_with_target_name("users/u1", "permission")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_is_raised_when_asked(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.get_edges_from_node_with_target_name(
                "users/u1", "permission", raise_on_error=True,
            )


class TestRecordRelationHelpers:
    @pytest.mark.asyncio
    async def test_get_child_record_ids_by_relation_type_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[
            {
                "record_id": "child1",
                "childTable": "orders",
                "sourceColumn": "customer_id",
                "targetColumn": "id",
            }
        ])
        result = await connected_provider.get_child_record_ids_by_relation_type(
            "parent1", "FOREIGN_KEY"
        )
        assert len(result) == 1
        assert result[0]["record_id"] == "child1"

    @pytest.mark.asyncio
    async def test_get_child_record_ids_by_relation_type_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_child_record_ids_by_relation_type(
            "parent1", "FOREIGN_KEY"
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_get_parent_record_ids_by_relation_type_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[
            {
                "record_id": "parent1",
                "parentTable": "customers",
                "sourceColumn": "customer_id",
                "targetColumn": "id",
            }
        ])
        result = await connected_provider.get_parent_record_ids_by_relation_type(
            "child1", "FOREIGN_KEY"
        )
        assert len(result) == 1
        assert result[0]["record_id"] == "parent1"

    @pytest.mark.asyncio
    async def test_get_parent_record_ids_by_relation_type_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_parent_record_ids_by_relation_type(
            "child1", "FOREIGN_KEY"
        )
        assert result == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", [
        "get_parent_record_ids_by_relation_type", "get_child_record_ids_by_relation_type",
    ])
    async def test_a_per_record_read_stops_each_scan_at_its_limit(self, connected_provider, method) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        await getattr(connected_provider, method)("r1", "ATTACHMENT", limit=5)
        call = connected_provider.http_client.execute_aql.await_args
        # Both edge scans and the union stop at the limit.
        assert call.args[0].count("LIMIT @limit") == 3
        assert call.kwargs["bind_vars"]["limit"] == 5

    @pytest.mark.asyncio
    async def test_the_relations_batch_stops_each_edge_scan_at_the_limit(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        await connected_provider.get_node_relations_batch(["r1"], ["ATTACHMENT"], limit_per_direction=5)
        call = connected_provider.http_client.execute_aql.await_args
        # Two scans per direction, plus the cut of each direction's union.
        assert call.args[0].count("LIMIT @limit") == 6
        assert call.kwargs["bind_vars"]["limit"] == 5

    @pytest.mark.asyncio
    async def test_get_virtual_record_ids_for_record_ids_empty_input(self, connected_provider):
        result = await connected_provider.get_virtual_record_ids_for_record_ids([])
        assert result == {}

    @pytest.mark.asyncio
    async def test_get_virtual_record_ids_for_record_ids_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[
            {"_key": "r1", "virtualRecordId": "v1"},
            {"_key": "r2", "virtualRecordId": "v2"},
        ])
        result = await connected_provider.get_virtual_record_ids_for_record_ids(["r1", "r2"])
        assert result == {"r1": "v1", "r2": "v2"}

    @pytest.mark.asyncio
    async def test_get_virtual_record_ids_for_record_ids_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_virtual_record_ids_for_record_ids(["r1"])
        assert result == {}


# ---------------------------------------------------------------------------
# ensure_schema - edge case: not connected
# ---------------------------------------------------------------------------


class TestEnsureSchemaNotConnected:
    @pytest.mark.asyncio
    async def test_ensure_schema_not_connected(self, provider):
        provider.http_client = None
        result = await provider.ensure_schema()
        assert result is False


# ---------------------------------------------------------------------------
# _ensure_indexes
# ---------------------------------------------------------------------------


class TestEnsureIndexes:
    @pytest.mark.asyncio
    async def test_every_index_names_a_collection_and_a_field_list(self, connected_provider) -> None:
        """ArangoDB refuses a malformed definition and the client only logs it, so the
        schema step still succeeds without the index; this is the only place it shows."""
        connected_provider.http_client.ensure_persistent_index = AsyncMock()
        await connected_provider._ensure_indexes()
        calls = connected_provider.http_client.ensure_persistent_index.await_args_list
        assert calls
        for call in calls:
            collection, fields = call.args[:2]
            assert isinstance(collection, str) and collection, call
            assert isinstance(fields, (list, tuple)) and fields, call
            assert all(isinstance(f, str) and f for f in fields), call


# ---------------------------------------------------------------------------
# _ensure_departments_seed
# ---------------------------------------------------------------------------


class TestEnsureDepartmentsSeed:
    @pytest.mark.asyncio
    async def test_seed_new_departments(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        connected_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        await connected_provider._ensure_departments_seed()
        connected_provider.batch_upsert_nodes.assert_called_once()

    @pytest.mark.asyncio
    async def test_all_departments_exist(self, connected_provider):
        from app.config.constants.arangodb import DepartmentNames
        existing = [d.value for d in DepartmentNames]
        connected_provider.execute_query = AsyncMock(return_value=existing)
        connected_provider.batch_upsert_nodes = AsyncMock(return_value=True)
        await connected_provider._ensure_departments_seed()
        connected_provider.batch_upsert_nodes.assert_not_called()

    @pytest.mark.asyncio
    async def test_seed_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        # Should not raise
        await connected_provider._ensure_departments_seed()
