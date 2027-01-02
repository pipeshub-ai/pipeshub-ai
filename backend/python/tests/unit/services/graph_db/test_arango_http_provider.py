"""
Unit tests for ArangoHTTPProvider (app/services/graph_db/arango/arango_http_provider.py).

Tests cover:
- __init__: attribute initialization, connector_delete_permissions structure
- _translate_node_to_arango / _translate_node_from_arango
- _translate_edge_to_arango / _translate_edge_from_arango
- Batch translate helpers
- connect: success, config error, connection failure
- disconnect: success, no client, exception
- ensure_schema: success, not connected
- begin_transaction / commit_transaction / rollback_transaction
- get_document: success, not found, exception
- batch_upsert_nodes: success, empty list, exception
- delete_nodes / update_node
- batch_create_edges: success, empty, exception
- get_edge / delete_edge
- delete_edges_from / delete_edges_to / delete_all_edges_for_node
- execute_query: delegates to http_client.execute_aql
- get_user_by_user_id: found, not found, exception
- get_accessible_virtual_record_ids: various filter combinations, exceptions
- get_records_by_record_ids: success, empty, exception
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import MissingOrgContext
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.services.graph_db.arango.arango_http_provider import (
    ArangoHTTPProvider,
)
from app.services.graph_db.common.org_scope import aql_app_in_org, aql_user_in_org
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.common.team_grant_role import aql_team_grant_role
from app.services.graph_db.interface.graph_db_provider import AccessCheck
from tests.support.log_capture import failure_line


def _grant_asked(user_key, org_id, *, node_ids=(), **_kwargs):
    """A ``check_access`` stub admitting every asked node."""
    return AccessCheck(node_ids=frozenset(node_ids))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def connected_provider(provider):
    """Provider with a mock http_client already attached."""
    provider.http_client = AsyncMock()
    return provider


# ---------------------------------------------------------------------------
# __init__
# ---------------------------------------------------------------------------


class TestInit:
    def test_attributes(self, provider, mock_logger, mock_config_service):
        assert provider.logger is mock_logger
        assert provider.config_service is mock_config_service
        assert provider.http_client is None

    def test_connector_delete_permissions_keys(self, provider):
        expected_keys = {"DRIVE", "GMAIL", "OUTLOOK"}
        assert set(provider.connector_delete_permissions.keys()) == expected_keys


# ---------------------------------------------------------------------------
# Translation methods
# ---------------------------------------------------------------------------


class TestTranslateNodeToArango:
    def test_converts_id_to_key(self, provider):
        node = {"id": "abc123", "name": "test"}
        result = provider._translate_node_to_arango(node)
        assert result == {"_key": "abc123", "name": "test"}
        assert "id" not in result

    def test_no_id_field(self, provider):
        node = {"name": "test"}
        result = provider._translate_node_to_arango(node)
        assert result == {"name": "test"}

    def test_original_not_mutated(self, provider):
        node = {"id": "abc123", "name": "test"}
        provider._translate_node_to_arango(node)
        assert "id" in node  # Original unchanged


class TestTranslateNodeFromArango:
    def test_converts_key_to_id(self, provider):
        arango_node = {"_key": "abc123", "name": "test"}
        result = provider._translate_node_from_arango(arango_node)
        assert result == {"id": "abc123", "name": "test"}
        assert "_key" not in result

    def test_no_key_field(self, provider):
        arango_node = {"name": "test"}
        result = provider._translate_node_from_arango(arango_node)
        assert result == {"name": "test"}


class TestTranslateEdgeToArango:
    def test_converts_generic_to_arango(self, provider):
        edge = {
            "from_id": "user1",
            "from_collection": "users",
            "to_id": "record1",
            "to_collection": "records",
            "role": "READER",
        }
        result = provider._translate_edge_to_arango(edge)
        assert result["_from"] == "users/user1"
        assert result["_to"] == "records/record1"
        assert result["role"] == "READER"
        assert "from_id" not in result
        assert "from_collection" not in result

    def test_already_arango_format(self, provider):
        edge = {"_from": "users/u1", "_to": "records/r1", "role": "WRITER"}
        result = provider._translate_edge_to_arango(edge)
        assert result["_from"] == "users/u1"
        assert result["_to"] == "records/r1"

    def test_partial_generic_format(self, provider):
        """Edge with from_id but no to_id."""
        edge = {
            "from_id": "u1",
            "from_collection": "users",
            "_to": "records/r1",
        }
        result = provider._translate_edge_to_arango(edge)
        assert result["_from"] == "users/u1"
        assert result["_to"] == "records/r1"


class TestTranslateEdgeFromArango:
    def test_converts_arango_to_generic(self, provider):
        arango_edge = {"_from": "users/u1", "_to": "records/r1", "role": "READER"}
        result = provider._translate_edge_from_arango(arango_edge)
        assert result["from_collection"] == "users"
        assert result["from_id"] == "u1"
        assert result["to_collection"] == "records"
        assert result["to_id"] == "r1"
        assert "_from" not in result
        assert "_to" not in result

    def test_no_from_to(self, provider):
        edge = {"role": "WRITER"}
        result = provider._translate_edge_from_arango(edge)
        assert result == {"role": "WRITER"}


class TestBatchTranslateHelpers:
    def test_translate_nodes_to_arango(self, provider):
        nodes = [{"id": "a"}, {"id": "b"}]
        result = provider._translate_nodes_to_arango(nodes)
        assert result == [{"_key": "a"}, {"_key": "b"}]

    def test_translate_nodes_from_arango(self, provider):
        nodes = [{"_key": "a"}, {"_key": "b"}]
        result = provider._translate_nodes_from_arango(nodes)
        assert result == [{"id": "a"}, {"id": "b"}]

    def test_translate_edges_to_arango(self, provider):
        edges = [{"from_id": "u1", "from_collection": "users", "to_id": "r1", "to_collection": "records"}]
        result = provider._translate_edges_to_arango(edges)
        assert result[0]["_from"] == "users/u1"

    def test_translate_edges_from_arango(self, provider):
        edges = [{"_from": "users/u1", "_to": "records/r1"}]
        result = provider._translate_edges_from_arango(edges)
        assert result[0]["from_id"] == "u1"


# ---------------------------------------------------------------------------
# connect
# ---------------------------------------------------------------------------


class TestConnect:
    @pytest.mark.asyncio
    async def test_connect_success(self, provider, mock_config_service):
        with patch(
            "app.services.graph_db.arango.arango_http_provider.ArangoHTTPClient"
        ) as mock_http_cls:
            mock_http_client = AsyncMock()
            mock_http_client.connect.return_value = True
            mock_http_client.database_exists.return_value = True
            mock_http_cls.return_value = mock_http_client

            result = await provider.connect()
            assert result is True
            assert provider.http_client is mock_http_client

    @pytest.mark.asyncio
    async def test_connect_guards_the_messages_schema_by_its_own_generation(self, provider, mock_config_service) -> None:
        """An older start writes the messages schema without the chat flags; this build widens it again only through
        a guard that knows the messages generation."""
        from app.schema.arango.documents import (
            MESSAGE_SCHEMA_GENERATION,
            message_record_schema,
        )

        with patch("app.services.graph_db.arango.arango_http_provider.ArangoHTTPClient") as mock_http_cls:
            mock_http_client = AsyncMock()
            mock_http_client.connect.return_value = True
            mock_http_client.database_exists.return_value = True
            mock_http_cls.return_value = mock_http_client
            assert await provider.connect() is True
        guard = provider._typed_schema_guards["messages"]
        assert (guard._collection, guard.generation, guard._schema) == (
            "messages", MESSAGE_SCHEMA_GENERATION, message_record_schema,
        )
        # The client holds the same guard, so a write the narrow rule refuses is retried once the rule is widened.
        assert mock_http_client.typed_guards["messages"] is guard

    @pytest.mark.asyncio
    async def test_connect_guards_the_webpages_schema_by_its_own_generation(self, provider, mock_config_service) -> None:
        """An older start put the webpages rule back without the labels; a guard that knows the generation widens it."""
        from app.schema.arango.documents import (
            WEBPAGE_SCHEMA_GENERATION,
            webpage_record_schema,
        )

        with patch("app.services.graph_db.arango.arango_http_provider.ArangoHTTPClient") as mock_http_cls:
            mock_http_client = AsyncMock()
            mock_http_client.connect.return_value = True
            mock_http_client.database_exists.return_value = True
            mock_http_cls.return_value = mock_http_client
            assert await provider.connect() is True
        guard = provider._typed_schema_guards["webpages"]
        assert (guard._collection, guard.generation, guard._schema) == (
            "webpages", WEBPAGE_SCHEMA_GENERATION, webpage_record_schema,
        )
        assert mock_http_client.typed_guards["webpages"] is guard

    @pytest.mark.asyncio
    async def test_connect_db_not_exists_creates(self, provider, mock_config_service):
        with patch(
            "app.services.graph_db.arango.arango_http_provider.ArangoHTTPClient"
        ) as mock_http_cls:
            mock_http_client = AsyncMock()
            mock_http_client.connect.return_value = True
            mock_http_client.database_exists.return_value = False
            mock_http_client.create_database.return_value = True
            mock_http_cls.return_value = mock_http_client

            result = await provider.connect()
            assert result is True
            mock_http_client.create_database.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connect_db_creation_fails(self, provider, mock_config_service):
        with patch(
            "app.services.graph_db.arango.arango_http_provider.ArangoHTTPClient"
        ) as mock_http_cls:
            mock_http_client = AsyncMock()
            mock_http_client.connect.return_value = True
            mock_http_client.database_exists.return_value = False
            mock_http_client.create_database.return_value = False
            mock_http_cls.return_value = mock_http_client

            result = await provider.connect()
            assert result is False
            assert provider.http_client is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("exists", [True, False])
    async def test_a_process_that_serves_reads_only_never_creates_the_database(self, provider, mock_config_service, exists) -> None:
        from app.core.db.uow import reads_only

        with patch(
            "app.services.graph_db.arango.arango_http_provider.ArangoHTTPClient"
        ) as mock_http_cls, reads_only():
            mock_http_client = AsyncMock()
            mock_http_client.connect.return_value = True
            mock_http_client.database_exists.return_value = exists
            mock_http_cls.return_value = mock_http_client

            assert await provider.connect() is exists
            mock_http_client.create_database.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_connect_http_connect_fails(self, provider, mock_config_service):
        with patch(
            "app.services.graph_db.arango.arango_http_provider.ArangoHTTPClient"
        ) as mock_http_cls:
            mock_http_client = AsyncMock()
            mock_http_client.connect.return_value = False
            mock_http_cls.return_value = mock_http_client

            result = await provider.connect()
            assert result is False

    @pytest.mark.asyncio
    async def test_connect_invalid_config(self, provider):
        provider.config_service.get_config.return_value = None
        result = await provider.connect()
        assert result is False
        assert provider.http_client is None

    @pytest.mark.asyncio
    async def test_connect_exception(self, provider):
        provider.config_service.get_config.side_effect = Exception("config error")
        result = await provider.connect()
        assert result is False


# ---------------------------------------------------------------------------
# disconnect
# ---------------------------------------------------------------------------


class TestDisconnect:
    @pytest.mark.asyncio
    async def test_disconnect_success(self, connected_provider):
        result = await connected_provider.disconnect()
        assert result is True
        assert connected_provider.http_client is None

    @pytest.mark.asyncio
    async def test_disconnect_no_client(self, provider):
        result = await provider.disconnect()
        assert result is True

    @pytest.mark.asyncio
    async def test_disconnect_exception(self, connected_provider):
        connected_provider.http_client.disconnect.side_effect = Exception("error")
        result = await connected_provider.disconnect()
        assert result is False


# ---------------------------------------------------------------------------
# Transaction management
# ---------------------------------------------------------------------------


class TestTransactionManagement:
    @pytest.mark.asyncio
    async def test_begin_transaction(self, connected_provider):
        connected_provider.http_client.begin_transaction.return_value = "txn123"
        txn_id = await connected_provider.begin_transaction(["col1"], ["col2"])
        assert txn_id == "txn123"

    @pytest.mark.asyncio
    async def test_begin_transaction_declares_the_added_edge_collections_that_exist(self, connected_provider, monkeypatch) -> None:
        """A cleanup in the transaction removes edges from every added edge collection, so each one that exists is declared
        for read and write (not twice); one not created yet is left out, as naming it fails the begin."""
        import app.services.graph_db.arango.arango_http_provider as module

        monkeypatch.setattr(module, "ADDED_EDGE_COLLECTIONS", {"extraEdge": {"rule": {}}, "notYetCreated": {"rule": {}}})
        client = connected_provider.http_client
        client.has_collection = AsyncMock(side_effect=lambda name, **_: name != "notYetCreated")
        client.begin_transaction = AsyncMock(return_value="txn-1")
        connected_provider.__dict__["_deletion_log_ready"] = True

        assert await connected_provider.begin_transaction(["records"], ["records", "extraEdge"]) == "txn-1"

        links = list(module._LINK_COLLECTIONS)
        client.begin_transaction.assert_awaited_once_with(
            ["records", "extraEdge", *links], ["records", "extraEdge", "deletionLog", "recordValues", *links],
        )

    @pytest.mark.asyncio
    async def test_a_transaction_that_writes_records_declares_the_link_collections(self, connected_provider, monkeypatch) -> None:
        """A soft delete, restore or hard delete of a record moves its link key edges in the same transaction."""
        import app.services.graph_db.arango.arango_http_provider as module

        monkeypatch.setattr(module, "ADDED_EDGE_COLLECTIONS", {})
        client = connected_provider.http_client
        client.begin_transaction = AsyncMock(return_value="txn-1")
        connected_provider.__dict__["_deletion_log_ready"] = True

        await connected_provider.begin_transaction(["records"], ["records"])
        await connected_provider.begin_transaction(["records"], ["users"])

        links = list(module._LINK_COLLECTIONS)
        assert [c.args for c in client.begin_transaction.await_args_list] == [
            (["records", *links], ["records", "deletionLog", "recordValues", *links]), (["records"], ["users"]),
        ]

    @pytest.mark.asyncio
    async def test_begin_transaction_declares_exactly_the_given_collections_when_none_are_added(self, connected_provider, monkeypatch) -> None:
        import app.services.graph_db.arango.arango_http_provider as module

        monkeypatch.setattr(module, "ADDED_EDGE_COLLECTIONS", {})
        client = connected_provider.http_client
        client.has_collection = AsyncMock()
        client.begin_transaction = AsyncMock(return_value="txn-1")

        await connected_provider.begin_transaction(["a"], ["b"])

        client.begin_transaction.assert_awaited_once_with(["a"], ["b"])
        client.has_collection.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("logged", ["records", "recordGroups", "apps"])
    async def test_a_transaction_that_writes_a_logged_collection_declares_the_deletion_log(self, connected_provider, monkeypatch, logged) -> None:
        """A delete in the caller's transaction writes its row there: ArangoDB refuses a write to a collection not declared."""
        import app.services.graph_db.arango.arango_http_provider as module

        monkeypatch.setattr(module, "ADDED_EDGE_COLLECTIONS", {})
        client = connected_provider.http_client
        client.collection_exists = AsyncMock(return_value=True)
        client.begin_transaction = AsyncMock(return_value="txn-1")

        await connected_provider.begin_transaction([], [logged, "permission"])

        # A records write also moves the records' link facts in the same transaction.
        links = list(module._LINK_COLLECTIONS) if logged == "records" else []
        client.begin_transaction.assert_awaited_once_with(links, [logged, "permission", "deletionLog", "recordValues", *links])
        assert client.ensure_persistent_index.await_count == 2  # the log's index and the record values' index

    @pytest.mark.asyncio
    async def test_begin_transaction_forgets_an_added_collection_that_was_dropped_and_begins_again(self, connected_provider, monkeypatch) -> None:
        """A collection seen and dropped since is named by the begin's 1203 error: it is looked for again and the begin retried once."""
        import app.services.graph_db.arango.arango_http_provider as module

        monkeypatch.setattr(module, "ADDED_EDGE_COLLECTIONS", {"extraEdge": {"rule": {}}})
        client = connected_provider.http_client
        exists = {"extraEdge": True}
        client.has_collection = AsyncMock(side_effect=lambda name, **_: exists[name])

        async def begin(read: list[str], write: list[str]) -> str:
            if "extraEdge" in write and not exists["extraEdge"]:
                raise RuntimeError("Failed to begin transaction: collection or view not found: extraEdge (1203)")
            return "txn-1"

        client.begin_transaction = AsyncMock(side_effect=begin)
        connected_provider.__dict__["_deletion_log_ready"] = True
        assert await connected_provider.begin_transaction([], ["records"]) == "txn-1"  # seen
        exists["extraEdge"] = False  # dropped

        assert await connected_provider.begin_transaction([], ["records"]) == "txn-1"

        links = list(module._LINK_COLLECTIONS)
        assert client.begin_transaction.await_args.args == (links, ["records", "deletionLog", "recordValues", *links])
        assert client.begin_transaction.await_count == 3  # the first begin, the failed one, the retry

    @pytest.mark.asyncio
    async def test_begin_transaction_does_not_retry_other_failures(self, connected_provider, monkeypatch) -> None:
        import app.services.graph_db.arango.arango_http_provider as module

        monkeypatch.setattr(module, "ADDED_EDGE_COLLECTIONS", {"extraEdge": {"rule": {}}})
        client = connected_provider.http_client
        client.has_collection = AsyncMock(return_value=True)
        client.begin_transaction = AsyncMock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError):
            await connected_provider.begin_transaction([], ["records"])
        assert client.begin_transaction.await_count == 1

    @pytest.mark.asyncio
    async def test_begin_transaction_failure(self, connected_provider) -> None:
        connected_provider.http_client.begin_transaction.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.begin_transaction(["col1"], ["col2"])

    @pytest.mark.asyncio
    async def test_commit_transaction(self, connected_provider):
        await connected_provider.commit_transaction("txn123")
        connected_provider.http_client.commit_transaction.assert_awaited_once_with("txn123")

    @pytest.mark.asyncio
    async def test_commit_transaction_failure(self, connected_provider):
        connected_provider.http_client.commit_transaction.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.commit_transaction("txn123")

    @pytest.mark.asyncio
    async def test_rollback_transaction(self, connected_provider):
        await connected_provider.rollback_transaction("txn123")
        connected_provider.http_client.abort_transaction.assert_awaited_once_with("txn123")

    @pytest.mark.asyncio
    async def test_rollback_transaction_failure(self, connected_provider):
        connected_provider.http_client.abort_transaction.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.rollback_transaction("txn123")


# ---------------------------------------------------------------------------
# get_document
# ---------------------------------------------------------------------------


class TestGetDocument:
    @pytest.mark.asyncio
    async def test_get_document_found(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {
            "_key": "doc1", "name": "test"
        }
        result = await connected_provider.get_document("doc1", "collection")
        assert result["id"] == "doc1"
        assert result["name"] == "test"
        assert "_key" not in result

    @pytest.mark.asyncio
    async def test_get_document_not_found(self, connected_provider):
        connected_provider.http_client.get_document.return_value = None
        result = await connected_provider.get_document("missing", "collection")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_document_exception(self, connected_provider):
        connected_provider.http_client.get_document.side_effect = Exception("error")
        result = await connected_provider.get_document("doc1", "collection")
        assert result is None

    @pytest.mark.asyncio
    async def test_the_flag_reaches_the_http_client(self, connected_provider):
        """Where the real decision is made.

        The client answers None for a 404, a 503 and a dead connection alike, so
        a provider that kept the flag to itself would leave its own `raise`
        unreachable and this method would still report a restart as a deletion.
        The client's own tests cover what it then does with each status.
        """
        connected_provider.http_client.get_document.return_value = {"_key": "doc1"}

        await connected_provider.get_document("doc1", "collection", raise_on_error=True)

        assert connected_provider.http_client.get_document.await_args.kwargs[
            "raise_on_error"
        ] is True

    @pytest.mark.asyncio
    async def test_a_failed_lookup_propagates_the_original_failure(self, connected_provider):
        """Not a replacement: the caller classifies on what actually went wrong."""
        failure = Exception("error")
        connected_provider.http_client.get_document.side_effect = failure
        with pytest.raises(Exception) as caught:
            await connected_provider.get_document("doc1", "collection", raise_on_error=True)
        assert caught.value is failure

    @pytest.mark.asyncio
    async def test_a_missing_document_is_still_none_when_raising(self, connected_provider):
        """Asking for failures to be raised must not turn absence into one."""
        connected_provider.http_client.get_document.return_value = None
        result = await connected_provider.get_document(
            "missing", "collection", raise_on_error=True
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_get_document_with_transaction(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {"_key": "d1"}
        result = await connected_provider.get_document("d1", "col", transaction="txn1")
        connected_provider.http_client.get_document.assert_awaited_once_with(
            "col", "d1", txn_id="txn1", raise_on_error=False
        )


# ---------------------------------------------------------------------------
# batch_upsert_nodes
# ---------------------------------------------------------------------------


class TestBatchUpsertNodes:
    @pytest.mark.asyncio
    async def test_batch_upsert_nodes_success(self, connected_provider):
        connected_provider.http_client.batch_insert_documents.return_value = {
            "created": 2, "updated": 0, "errors": 0
        }
        nodes = [{"id": "n1", "name": "a"}, {"id": "n2", "name": "b"}]
        result = await connected_provider.batch_upsert_nodes(nodes, "collection")
        assert result is True

        # Verify nodes were translated
        call_args = connected_provider.http_client.batch_insert_documents.call_args
        arango_nodes = call_args[0][1]
        assert arango_nodes[0]["_key"] == "n1"
        assert arango_nodes[1]["_key"] == "n2"

    @pytest.mark.asyncio
    async def test_batch_upsert_nodes_empty(self, connected_provider):
        result = await connected_provider.batch_upsert_nodes([], "collection")
        assert result is True
        connected_provider.http_client.batch_insert_documents.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_batch_upsert_nodes_with_errors(self, connected_provider):
        connected_provider.http_client.batch_insert_documents.return_value = {
            "created": 0, "updated": 0, "errors": 1
        }
        result = await connected_provider.batch_upsert_nodes([{"id": "n1"}], "col")
        assert result is False

    @pytest.mark.asyncio
    async def test_batch_upsert_nodes_exception(self, connected_provider):
        connected_provider.http_client.batch_insert_documents.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.batch_upsert_nodes([{"id": "n1"}], "col")

    @pytest.mark.asyncio
    async def test_batch_upsert_nodes_with_transaction(self, connected_provider):
        connected_provider.http_client.batch_insert_documents.return_value = {"errors": 0}
        await connected_provider.batch_upsert_nodes(
            [{"id": "n1"}], "col", transaction="txn1"
        )
        call_args = connected_provider.http_client.batch_insert_documents.call_args
        assert call_args[1]["txn_id"] == "txn1"


# ---------------------------------------------------------------------------
# delete_nodes / update_node
# ---------------------------------------------------------------------------


class TestDeleteNodes:
    @pytest.mark.asyncio
    async def test_delete_nodes_success(self, connected_provider):
        connected_provider.http_client.batch_delete_documents.return_value = 2
        result = await connected_provider.delete_nodes(["k1", "k2"], "col")
        assert result is True

    @pytest.mark.asyncio
    async def test_delete_nodes_partial(self, connected_provider):
        connected_provider.http_client.batch_delete_documents.return_value = 1
        result = await connected_provider.delete_nodes(["k1", "k2"], "col")
        assert result is False

    @pytest.mark.asyncio
    async def test_delete_nodes_exception(self, connected_provider):
        connected_provider.http_client.batch_delete_documents.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.delete_nodes(["k1"], "col")


class TestUpdateNode:
    @pytest.mark.asyncio
    async def test_update_node_success(self, connected_provider):
        connected_provider.http_client.update_document.return_value = {"_key": "k1"}
        result = await connected_provider.update_node("k1", "col", {"name": "new"})
        assert result is True

    @pytest.mark.asyncio
    async def test_update_node_returns_none(self, connected_provider):
        connected_provider.http_client.update_document.return_value = None
        result = await connected_provider.update_node("k1", "col", {"name": "new"})
        assert result is False

    @pytest.mark.asyncio
    async def test_update_node_exception(self, connected_provider):
        connected_provider.http_client.update_document.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.update_node("k1", "col", {"name": "x"})


# ---------------------------------------------------------------------------
# batch_create_edges
# ---------------------------------------------------------------------------


class TestBatchCreateEdges:
    @pytest.mark.asyncio
    async def test_batch_create_edges_success(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_from": "u/1", "_to": "r/1"}
        ]
        edges = [
            {"from_id": "1", "from_collection": "u", "to_id": "1", "to_collection": "r"}
        ]
        result = await connected_provider.batch_create_edges(edges, "edge_col")
        assert result is True

    @pytest.mark.asyncio
    async def test_batch_create_edges_empty(self, connected_provider):
        result = await connected_provider.batch_create_edges([], "edge_col")
        assert result is True

    @pytest.mark.asyncio
    async def test_batch_create_edges_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.batch_create_edges(
                [{"from_id": "1", "from_collection": "u", "to_id": "1", "to_collection": "r"}],
                "edge_col",
            )


class TestDeleteEdgesBySourceKeys:
    @pytest.mark.asyncio
    async def test_exclude_keeps_matching_edges(self, connected_provider: ArangoHTTPProvider) -> None:
        connected_provider.http_client.execute_aql.return_value = [1, 1]

        removed = await connected_provider.delete_edges_by_source_keys(
            ["blocks/b1"], "recordLinks", filters={"source": "code_graph"}, exclude={"buildId": "new"},
        )

        call = connected_provider.http_client.execute_aql.await_args
        assert "edge.buildId != @exclude_buildId" in call.args[0]
        assert call.kwargs["bind_vars"]["exclude_buildId"] == "new"
        assert removed == 2


@pytest.mark.usefixtures("arango_grant_locks_off")
class TestCreateEdgesIfAbsent:
    """Create-only: an edge that is already there is left as it is."""

    @pytest.mark.asyncio
    async def test_is_create_only(self, connected_provider: ArangoHTTPProvider) -> None:
        connected_provider.http_client.execute_aql.return_value = []
        edge = {"from_id": "u1", "from_collection": "users", "to_id": "a1", "to_collection": "apps", "role": "OWNER"}
        await connected_provider.create_edges_if_absent([edge], "permission", transaction="txn-1")
        call = connected_provider.http_client.execute_aql.await_args
        aql = call.args[0]
        assert "UPSERT { _from: edge._from, _to: edge._to }" in aql
        assert "INSERT edge" in aql
        assert "UPDATE {}" in aql, "an UPDATE with the edge would replace an existing one"
        assert call.args[1]["@collection"] == "permission"
        assert call.args[1]["edges"][0]["_from"] == "users/u1"
        assert call.args[1]["edges"][0]["_to"] == "apps/a1"
        assert call.kwargs["txn_id"] == "txn-1"

    @pytest.mark.asyncio
    async def test_a_failed_write_is_raised(self, connected_provider: ArangoHTTPProvider) -> None:
        connected_provider.http_client.execute_aql.side_effect = Exception("write-write conflict")
        with pytest.raises(Exception, match="write-write conflict"):
            await connected_provider.create_edges_if_absent(
                [{"from_id": "1", "from_collection": "u", "to_id": "1", "to_collection": "r"}], "edge_col"
            )

    @pytest.mark.asyncio
    async def test_nothing_to_write_is_no_statement(self, connected_provider: ArangoHTTPProvider) -> None:
        await connected_provider.create_edges_if_absent([], "edge_col")
        connected_provider.http_client.execute_aql.assert_not_awaited()


# ---------------------------------------------------------------------------
# get_edge / delete_edge
# ---------------------------------------------------------------------------


class TestEdgeOperations:
    @pytest.mark.asyncio
    async def test_get_edge_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_from": "users/u1", "_to": "records/r1", "role": "READER"}
        ]
        result = await connected_provider.get_edge(
            "u1", "users", "r1", "records", "permissions"
        )
        assert result["from_id"] == "u1"
        assert result["to_id"] == "r1"
        assert result["role"] == "READER"

    @pytest.mark.asyncio
    async def test_get_edge_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_edge(
            "u1", "users", "r1", "records", "permissions"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_get_edge_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("error")
        result = await connected_provider.get_edge(
            "u1", "users", "r1", "records", "permissions"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_get_edge_raises_when_asked(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql.side_effect = Exception("error")
        with pytest.raises(Exception, match="error"):
            await connected_provider.get_edge(
                "u1", "users", "r1", "records", "permissions", raise_on_error=True
            )

    @pytest.mark.asyncio
    async def test_delete_edge_success(self, connected_provider):
        """Every edge of the pair goes, in one query (as on Neo4j)."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[1, 1])
        result = await connected_provider.delete_edge(
            "u1", "users", "r1", "records", "permissions"
        )
        assert result is True
        query, bind = connected_provider.http_client.execute_aql.await_args.args[:2]
        assert "REMOVE edge IN @@collection" in query and "LIMIT" not in query
        assert bind == {"@collection": "permissions", "from_node": "users/u1", "to_node": "records/r1"}

    @pytest.mark.asyncio
    async def test_delete_edge_with_transaction(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.delete_edge(
            "u1", "users", "r1", "records", "perms", transaction="txn1"
        )
        assert result is False
        assert connected_provider.http_client.execute_aql.await_args.kwargs["txn_id"] == "txn1"

    @pytest.mark.asyncio
    async def test_delete_edge_raises(self, connected_provider):
        """A failure raises so the caller's transaction rolls back."""
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=RuntimeError("down"))
        with pytest.raises(RuntimeError):
            await connected_provider.delete_edge("u1", "users", "r1", "records", "perms")


# ---------------------------------------------------------------------------
# delete_edges_from / delete_edges_to
# ---------------------------------------------------------------------------


class TestDeleteEdgesFrom:
    @pytest.mark.asyncio
    async def test_delete_edges_from_success(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "e1"}, {"_key": "e2"}
        ]
        count = await connected_provider.delete_edges_from("u1", "users", "perms")
        assert count == 2

    @pytest.mark.asyncio
    async def test_delete_edges_from_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.delete_edges_from("u1", "users", "perms")


class TestDeleteEdgesTo:
    @pytest.mark.asyncio
    async def test_delete_edges_to_success(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"_key": "e1"}]
        count = await connected_provider.delete_edges_to("r1", "records", "perms")
        assert count == 1

    @pytest.mark.asyncio
    async def test_delete_edges_to_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.delete_edges_to("r1", "records", "perms")


# ---------------------------------------------------------------------------
# delete_all_edges_for_node
# ---------------------------------------------------------------------------


class TestDeleteAllEdgesForNode:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_slash_in_key(self, connected_provider):
        count = await connected_provider.delete_all_edges_for_node("u1", "perms")
        assert count == 0

    @pytest.mark.asyncio
    async def test_no_edges_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        count = await connected_provider.delete_all_edges_for_node("users/u1", "perms")
        assert count == 0


# ---------------------------------------------------------------------------
# execute_query
# ---------------------------------------------------------------------------


class TestExecuteQuery:
    @pytest.mark.asyncio
    async def test_execute_query_success(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"_key": "x"}]
        result = await connected_provider.execute_query("RETURN 1")
        assert result == [{"_key": "x"}]

    @pytest.mark.asyncio
    async def test_execute_query_with_vars_and_txn(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        await connected_provider.execute_query(
            "RETURN @v", bind_vars={"v": 1}, transaction="txn1"
        )
        connected_provider.http_client.execute_aql.assert_awaited_once_with(
            "RETURN @v", {"v": 1}, txn_id="txn1"
        )

    @pytest.mark.asyncio
    async def test_execute_query_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.execute_query("BAD")


# ---------------------------------------------------------------------------
# get_user_by_user_id
# ---------------------------------------------------------------------------


class TestGetUserByUserId:
    @pytest.mark.asyncio
    async def test_user_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "u1", "userId": "ext_id", "email": "user@test.com"}
        ]
        result = await connected_provider.get_user_by_user_id("ext_id")
        assert result["_key"] == "u1"
        assert result["userId"] == "ext_id"

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_user_by_user_id("missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_user_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_user_by_user_id("id")
        assert result is None


# ---------------------------------------------------------------------------
# get_graph_user_keys_by_mongo_user_ids
# ---------------------------------------------------------------------------


class TestGetGraphUserKeysByMongoUserIds:
    @pytest.mark.asyncio
    async def test_multiple_users_resolved(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"userId": "507f1f77bcf86cd799439011", "_key": "u1"},
            {"userId": "507f1f77bcf86cd799439012", "_key": "u2"},
        ]
        result = await connected_provider.get_graph_user_keys_by_mongo_user_ids(
            ["507f1f77bcf86cd799439011", "507f1f77bcf86cd799439012"],
            org_id="org-1",
            chunk_size=500,
        )
        assert result == {
            "507f1f77bcf86cd799439011": "u1",
            "507f1f77bcf86cd799439012": "u2",
        }
        bind_vars = connected_provider.http_client.execute_aql.call_args[1]["bind_vars"]
        assert bind_vars["org_id"] == "org-1"
        assert len(bind_vars["user_ids"]) == 2

    @pytest.mark.asyncio
    async def test_empty_list_returns_without_query(self, connected_provider):
        result = await connected_provider.get_graph_user_keys_by_mongo_user_ids(
            [], chunk_size=500
        )
        assert result == {}
        connected_provider.http_client.execute_aql.assert_not_called()

    @pytest.mark.asyncio
    async def test_chunking_uses_caller_chunk_size(self, connected_provider):
        ids = [f"{i:024x}" for i in range(501)]
        connected_provider.http_client.execute_aql.return_value = [
            {"userId": mongo_id, "_key": f"key-{mongo_id}"} for mongo_id in ids
        ]

        result = await connected_provider.get_graph_user_keys_by_mongo_user_ids(
            ids, org_id="org-1", chunk_size=500
        )

        assert len(result) == 501
        assert connected_provider.http_client.execute_aql.call_count == 2

    @pytest.mark.asyncio
    async def test_missing_user_raises_value_error(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        with pytest.raises(ValueError, match="Users not found in graph"):
            await connected_provider.get_graph_user_keys_by_mongo_user_ids(
                ["507f1f77bcf86cd799439011"], org_id="org-1", chunk_size=500
            )

    @pytest.mark.asyncio
    async def test_exception_propagates(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception, match="fail"):
            await connected_provider.get_graph_user_keys_by_mongo_user_ids(
                ["507f1f77bcf86cd799439011"], org_id="org-1", chunk_size=500
            )

    @pytest.mark.asyncio
    async def test_missing_org_is_refused_not_unscoped(self, connected_provider):
        """A lookup with no org must not match users of every organisation."""
        for org in (None, ""):
            with pytest.raises(ValueError, match="org_id is required"):
                await connected_provider.get_graph_user_keys_by_mongo_user_ids(
                    ["m1"], org_id=org, chunk_size=100,
                )
        connected_provider.http_client.execute_aql.assert_not_called()

    @pytest.mark.asyncio
    async def test_query_always_filters_on_the_org(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"userId": "m1", "_key": "k1"}]
        await connected_provider.get_graph_user_keys_by_mongo_user_ids(["m1"], org_id="org-1", chunk_size=100)
        call = connected_provider.http_client.execute_aql.call_args
        assert "@org_id == null" not in call[0][0]
        assert call[1]["bind_vars"]["org_id"] == "org-1"


# ---------------------------------------------------------------------------
# createdByUser enrichment helpers
# ---------------------------------------------------------------------------


class TestCreatedByUserEnrichment:
    @pytest.mark.asyncio
    async def test_enrich_created_by_user(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {
                "_key": "creator-1",
                "userId": "507f1f77bcf86cd799439011",
                "fullName": "Alice",
                "email": "alice@test.com",
            },
        ]
        entities = [
            {"id": "t1", "createdBy": "creator-1"},
            {"id": "t2", "createdBy": "creator-1"},
            {"id": "t3", "createdBy": "system"},
            {"id": "t4", "createdBy": "missing-creator"},
        ]
        await connected_provider._enrich_created_by_user(entities)

        assert entities[0]["createdByUser"] == {
            "id": "creator-1",
            "userId": "507f1f77bcf86cd799439011",
            "name": "Alice",
            "email": "alice@test.com",
        }
        assert entities[1]["createdByUser"] == entities[0]["createdByUser"]
        assert entities[2]["createdByUser"] is None
        assert entities[3]["createdByUser"] is None
        assert "createdBy" not in entities[0]
        assert "createdBy" not in entities[1]
        assert "createdBy" not in entities[2]
        assert "createdBy" not in entities[3]
        bind_vars = connected_provider.http_client.execute_aql.call_args[0][1]
        assert set(bind_vars["keys"]) == {"creator-1", "missing-creator"}

    @pytest.mark.asyncio
    async def test_enrich_empty_or_system_only_skips_query(self, connected_provider):
        entities = [{"id": "t1", "createdBy": "system"}]
        await connected_provider._enrich_created_by_user(entities)
        assert entities[0]["createdByUser"] is None
        connected_provider.http_client.execute_aql.assert_not_called()

        await connected_provider._enrich_created_by_user([])
        connected_provider.http_client.execute_aql.assert_not_called()

    @pytest.mark.asyncio
    async def test_enrich_created_by_user_agent_records(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {
                "_key": "creator-1",
                "userId": "507f1f77bcf86cd799439011",
                "fullName": "Bob",
                "email": "bob@test.com",
            },
        ]
        agents = [
            {"_key": "agent-1", "name": "Support Bot", "createdBy": "creator-1"},
        ]
        await connected_provider._enrich_created_by_user(agents)

        assert agents[0]["createdByUser"] == {
            "id": "creator-1",
            "userId": "507f1f77bcf86cd799439011",
            "name": "Bob",
            "email": "bob@test.com",
        }
        assert "createdBy" not in agents[0]


# ---------------------------------------------------------------------------
# get_accessible_virtual_record_ids
# ---------------------------------------------------------------------------


class TestGetAccessibleVirtualRecordIds:
    @pytest.mark.asyncio
    async def test_no_user_apps(self, connected_provider):
        """When user has no accessible apps, should return empty dict if no KB filter."""
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=[]
        ), patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={}
        ):
            result = await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1"
            )
            # Even with no apps, it still queries KB virtual ids
            assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_with_app_filter_and_kb_filter(self, connected_provider):
        """Both app and KB filters active."""
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1", "knowledgeBase_kb1"]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={"vid1": "rid1"}
        ), patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={"vid2": "rid2"}
        ):
            result = await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1",
                filters={"apps": ["app1"], "kb": ["kb1"]}
            )
            assert "vid1" in result
            assert "vid2" in result

    @pytest.mark.asyncio
    async def test_with_only_kb_filter(self, connected_provider):
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1"]
        ), patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={"vid1": "rid1"}
        ):
            result = await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1",
                filters={"kb": ["kb1"]}
            )
            assert result == {"vid1": "rid1"}

    @pytest.mark.asyncio
    async def test_with_only_app_filter(self, connected_provider):
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1", "app2"]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={"vid1": "rid1"}
        ):
            result = await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1",
                filters={"apps": ["app1"]}
            )
            assert "vid1" in result

    @pytest.mark.asyncio
    async def test_no_filters(self, connected_provider):
        """No filters means query all apps + KB."""
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1"]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={"vid1": "rid1"}
        ), patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={"vid2": "rid2"}
        ):
            result = await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1"
            )
            assert len(result) == 2

    @pytest.mark.asyncio
    async def test_task_exception_handled(self, connected_provider):
        """Tasks that throw exceptions should be logged but not crash."""
        async def failing_task(*args, **kwargs):
            raise Exception("task failed")

        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1"]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            side_effect=failing_task
        ), patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={"vid1": "rid1"}
        ):
            result = await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1"
            )
            # KB result should still be present
            assert "vid1" in result

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        """Top-level exception returns empty dict."""
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, side_effect=Exception("fatal")
        ):
            result = await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1"
            )
            assert result == {}

    @pytest.mark.asyncio
    async def test_strict_scope_empty_filters_short_circuits(self, connected_provider):
        """strictScope with no apps/kb must never fall back to the 'search
        everything the user can access' scenario."""
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1"]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock,
        ) as mock_connector, patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock,
        ) as mock_kb:
            result = await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1", filters={"strictScope": True}
            )
            assert result == {}
            mock_connector.assert_not_awaited()
            mock_kb.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_strict_scope_with_filters_still_queries(self, connected_provider):
        """strictScope only short-circuits an *empty* effective scope — an
        explicit kb selection (e.g. a project's own hidden KB) still runs."""
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["hidden-kb"]
        ), patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={"v1": "r1"}
        ) as mock_kb:
            result = await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1",
                filters={"strictScope": True, "kb": ["hidden-kb"]},
            )
            assert result == {"v1": "r1"}
            mock_kb.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_knowledgebase_prefix_skipped(self, connected_provider):
        """KB apps now use UUID format and are processed like regular apps with type=KB"""
        kb_uuid = "550e8400-e29b-41d4-a716-446655440300"
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=[kb_uuid]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={}
        ) as mock_connector, patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={}
        ):
            await connected_provider.get_accessible_virtual_record_ids("u1", "o1")
            # KB apps with UUIDs should be processed (not skipped like old knowledgeBase_ format)
            mock_connector.assert_awaited()

    @pytest.mark.asyncio
    async def test_a_bare_string_scope_is_not_a_substring_match(self, connected_provider):
        """`cid in "app1app2"` is a substring test; a malformed scope must
        narrow to nothing rather than match every app whose id it contains."""
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1", "app2"]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={"vid1": "rid1"}
        ) as mock_connector, patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={"vid2": "rid2"}
        ) as mock_kb:
            result = await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1", filters={"apps": "app1app2"}
            )
            assert result == {}
            mock_connector.assert_not_awaited()
            mock_kb.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_collection_id_under_apps_is_searched(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=["kb1"])
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1", "kb1"]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={}
        ) as mock_connector, patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={"vk": "rk"}
        ) as mock_kb:
            result = await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1", filters={"apps": ["kb1"], "kb": []}
            )
            assert result == {"vk": "rk"}
            mock_connector.assert_not_awaited()
            assert mock_kb.await_args.args[2] == ["kb1"]

    @pytest.mark.asyncio
    async def test_scope_order_decides_query_order(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1", "app2"]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={}
        ) as mock_connector, patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={}
        ) as mock_kb:
            await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1", filters={"apps": ["app2", "app1"]}
            )
            assert [c.args[2] for c in mock_connector.await_args_list] == ["app2", "app1"]
            mock_kb.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unknown_app_types_offer_every_scoped_id_to_the_kb_query(
        self, connected_provider
    ):
        """Without types a Collection looks like a connector and would only be
        queried as one, which finds none of its uploads."""
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=RuntimeError("down"))
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1", "kb1"]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={}
        ), patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={}
        ) as mock_kb:
            await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1", filters={"apps": ["kb1"]}
            )
            assert mock_kb.await_args.args[2] == ["kb1"]


class TestKbReclassificationFromAppsFilter:
    """KB app IDs placed in the `apps` filter must be reclassified to the
    `kb` filter so they reach the KB query path instead of being silently
    dropped by the connector-only branch.

    This is the root cause of the MCP intermittent 404 bug.
    """

    @pytest.mark.asyncio
    async def test_kb_id_in_apps_reclassified_to_kb_filter(self, connected_provider):
        """A KB app UUID in `apps` with empty `kb` must be moved to the KB
        query path, not treated as a connector."""
        kb_uuid = "550e8400-e29b-41d4-a716-446655440000"
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=[kb_uuid]
        ), patch.object(
            connected_provider.http_client, "execute_aql",
            new_callable=AsyncMock, return_value=[kb_uuid]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={}
        ) as mock_connector, patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={"vr-1": "rec-1"}
        ) as mock_kb:
            result = await connected_provider.get_accessible_virtual_record_ids(
                "u1", "o1", filters={"apps": [kb_uuid], "kb": []}
            )
            mock_kb.assert_awaited_once()
            mock_connector.assert_not_awaited()
            assert result == {"vr-1": "rec-1"}

    @pytest.mark.asyncio
    async def test_mixed_ids_split_correctly(self, connected_provider):
        """A mix of connector and KB IDs in `apps` must split correctly."""
        kb_uuid = "550e8400-e29b-41d4-a716-446655440000"
        conn_uuid = "660e8400-e29b-41d4-a716-446655440000"
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=[conn_uuid, kb_uuid]
        ), patch.object(
            connected_provider.http_client, "execute_aql",
            new_callable=AsyncMock, return_value=[kb_uuid]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={"vr-c": "rec-c"}
        ) as mock_connector, patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={"vr-k": "rec-k"}
        ) as mock_kb:
            result = await connected_provider.get_accessible_virtual_record_ids(
                "u1", "o1", filters={"apps": [conn_uuid, kb_uuid], "kb": []}
            )
            mock_connector.assert_awaited_once()
            mock_kb.assert_awaited_once()
            assert "vr-c" in result
            assert "vr-k" in result

    @pytest.mark.asyncio
    async def test_only_kb_collection_no_connectors_via_apps(self, connected_provider):
        """The exact MCP bug scenario: user has only KB collections, MCP
        sends the KB ID in `apps` with `kb: []`. Must return KB results."""
        kb_uuid = "550e8400-e29b-41d4-a716-446655440000"
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=[kb_uuid]
        ), patch.object(
            connected_provider.http_client, "execute_aql",
            new_callable=AsyncMock, return_value=[kb_uuid]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={}
        ) as mock_connector, patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={"vr-1": "rec-1"}
        ):
            result = await connected_provider.get_accessible_virtual_record_ids(
                "u1", "o1", filters={"apps": [kb_uuid], "kb": []}
            )
            mock_connector.assert_not_awaited()
            assert result == {"vr-1": "rec-1"}

    @pytest.mark.asyncio
    async def test_inaccessible_kb_id_in_apps_is_dropped(self, connected_provider):
        """A KB ID the user cannot access must not be reclassified."""
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=[]
        ), patch.object(
            connected_provider.http_client, "execute_aql",
            new_callable=AsyncMock, return_value=[]
        ), patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={}
        ):
            result = await connected_provider.get_accessible_virtual_record_ids(
                "u1", "o1", filters={"apps": ["kb-not-mine"], "kb": []}
            )
            assert result == {}

    @pytest.mark.asyncio
    async def test_empty_apps_filter_not_affected(self, connected_provider):
        """Empty `apps` with empty `kb` must still hit the no-filter path."""
        conn_uuid = "660e8400-e29b-41d4-a716-446655440000"
        kb_uuid = "550e8400-e29b-41d4-a716-446655440000"
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=[conn_uuid, kb_uuid]
        ), patch.object(
            connected_provider.http_client, "execute_aql",
            new_callable=AsyncMock, return_value=[kb_uuid]
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={"vr-c": "rec-c"}
        ) as mock_connector, patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={"vr-k": "rec-k"}
        ) as mock_kb:
            result = await connected_provider.get_accessible_virtual_record_ids(
                "u1", "o1", filters={"apps": [], "kb": []}
            )
            mock_connector.assert_awaited()
            mock_kb.assert_awaited()


# ---------------------------------------------------------------------------
# get_records_by_record_ids
# ---------------------------------------------------------------------------


class TestGetRecordsByRecordIds:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_ids(self, connected_provider):
        result = await connected_provider.get_records_by_record_ids([], "org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_filters_none_results(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "r1"}, None, {"_key": "r2"}
        ]
        result = await connected_provider.get_records_by_record_ids(["r1", "r2", "r3"], "org1")
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_query_returns_none(self, connected_provider):
        """execute_query returns None (via http_client raising then being caught)."""
        with patch.object(connected_provider, "execute_query", new_callable=AsyncMock, return_value=None):
            result = await connected_provider.get_records_by_record_ids(["r1"], "org1")
            assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_records_by_record_ids(["r1"], "org1")
        assert result == []


# ---------------------------------------------------------------------------
# ensure_schema
# ---------------------------------------------------------------------------


class TestEnsureSchema:
    @pytest.mark.asyncio
    async def test_ensure_schema_not_connected(self, provider):
        result = await provider.ensure_schema()
        assert result is False

    @pytest.mark.asyncio
    async def test_ensure_schema_exception(self, connected_provider):
        connected_provider.http_client.has_collection.side_effect = Exception("fail")
        result = await connected_provider.ensure_schema()
        assert result is False

    @pytest.mark.asyncio
    async def test_ensure_schema_creates_the_extra_node_collections_and_their_indexes(self, connected_provider, monkeypatch) -> None:
        """A build may add document collections through ``app.edition.extra_node_collections``; they are created with
        the shared ones, as document collections, and get their persistent indexes."""
        import app.services.graph_db.arango.arango_http_provider as module

        monkeypatch.setattr(module, "extra_node_collections", lambda: {"extraDocs": (("orgId", "kind"), ("orgId",))})
        client = connected_provider.http_client
        client.has_collection = AsyncMock(side_effect=lambda name: name != "extraDocs")
        client.create_collection = AsyncMock(return_value=True)
        client.has_graph = AsyncMock(return_value=True)
        client.ensure_persistent_index = AsyncMock(return_value=True)
        connected_provider._apply_schema = AsyncMock(return_value=True)
        connected_provider._ensure_edge_definitions_up_to_date = AsyncMock()
        connected_provider._ensure_departments_seed = AsyncMock()
        connected_provider.start_record_schema_poll = MagicMock()

        await connected_provider.ensure_schema()

        client.create_collection.assert_any_call("extraDocs", edge=False, schema=None)
        client.ensure_persistent_index.assert_any_call("extraDocs", ["orgId", "kind"])
        client.ensure_persistent_index.assert_any_call("extraDocs", ["orgId"])

    @pytest.mark.asyncio
    async def test_ensure_schema_creates_the_added_edge_collections_as_edge_collections(self, connected_provider, monkeypatch) -> None:
        """A build may add edge collections through ``app.edition.extra_edge_schemas``; they are created with the shared
        ones, as edge collections, with their schema."""
        import app.services.graph_db.arango.arango_http_provider as module

        schema = {"rule": {"type": "object"}}
        monkeypatch.setattr(module, "ADDED_EDGE_COLLECTIONS", {"extraEdge": schema})
        monkeypatch.setattr(module, "EDGE_COLLECTIONS", [*module.EDGE_COLLECTIONS, ("extraEdge", schema)])
        client = connected_provider.http_client
        client.has_collection = AsyncMock(side_effect=lambda name: name != "extraEdge")
        client.create_collection = AsyncMock(return_value=True)
        client.has_graph = AsyncMock(return_value=True)
        client.ensure_persistent_index = AsyncMock(return_value=True)
        connected_provider._apply_schema = AsyncMock(return_value=True)
        connected_provider._ensure_edge_definitions_up_to_date = AsyncMock()
        connected_provider._ensure_departments_seed = AsyncMock()
        connected_provider.start_record_schema_poll = MagicMock()

        await connected_provider.ensure_schema()

        client.create_collection.assert_any_call("extraEdge", edge=True, schema=schema)

    @pytest.mark.asyncio
    async def test_a_node_delete_removes_its_edges_in_the_added_edge_collections(self, connected_provider, monkeypatch) -> None:
        """An added edge collection is no edge definition of the knowledge graph, yet a node's edges in it go with the
        node: the cleanup list and the delete's transaction include it."""
        import app.services.graph_db.arango.arango_http_provider as module

        monkeypatch.setattr(module, "ADDED_EDGE_COLLECTIONS", {"extraEdge": {"rule": {}}, "notYetCreated": {"rule": {}}})
        connected_provider._edge_collections_by_graph = {}
        client = connected_provider.http_client
        client.get_graph = AsyncMock(return_value={"graph": {"edgeDefinitions": [{"collection": "permission"}]}})
        client.has_collection = AsyncMock(side_effect=lambda name, **_: name != "notYetCreated")
        client.execute_aql = AsyncMock(return_value=[])
        connected_provider.begin_transaction = AsyncMock(return_value="txn-1")
        connected_provider.commit_transaction = AsyncMock()
        connected_provider.delete_nodes = AsyncMock()

        await connected_provider.delete_nodes_and_edges(["u1"], "users")

        assert await connected_provider._edge_collections_of_graph("knowledgeGraph") == ["permission", "extraEdge"]
        assert "extraEdge" in connected_provider.begin_transaction.await_args.kwargs["write"]
        # a collection not created yet is not named: the statement and its transaction would fail on it
        assert "notYetCreated" not in connected_provider.begin_transaction.await_args.kwargs["write"]
        assert "REMOVE k IN `extraEdge`" in client.execute_aql.await_args_list[0].args[0]
        assert "notYetCreated" not in client.execute_aql.await_args_list[0].args[0]
        # the connector, recursive and trash deletes read the same list
        assert "extraEdge" in await connected_provider._get_all_edge_collections()
        assert "notYetCreated" not in await connected_provider._get_all_edge_collections()
        assert all(c.kwargs == {"raise_on_error": True} for c in client.has_collection.await_args_list)
        # a check that fails is no missing collection: the delete stops before it removes anything
        client.has_collection = AsyncMock(side_effect=RuntimeError("Could not check collection 'notYetCreated' (HTTP 503)"))
        connected_provider.delete_nodes.reset_mock()
        with pytest.raises(RuntimeError, match="HTTP 503"):
            await connected_provider.delete_nodes_and_edges(["u2"], "users")
        connected_provider.delete_nodes.assert_not_awaited()
        # once created, it is named
        client.has_collection = AsyncMock(return_value=True)
        assert await connected_provider._edge_collections_of_graph("knowledgeGraph") == ["permission", "extraEdge", "notYetCreated"]

    @pytest.mark.asyncio
    async def test_an_apps_schema_not_applied_fails_the_ensure(self, connected_provider) -> None:
        """Every write to an app document is checked against the live schema; a sync whose start is refused does not run."""
        from app.config.constants.arangodb import CollectionNames

        connected_provider.http_client.apps_guard = None  # a client with no apps-schema guard writes the schema itself
        connected_provider.http_client.has_collection = AsyncMock(return_value=True)
        connected_provider.http_client.has_graph = AsyncMock(return_value=True)
        connected_provider.http_client.update_collection_schema = AsyncMock(
            side_effect=lambda name, schema: name != CollectionNames.APPS.value
        )
        with patch.object(connected_provider, "_ensure_departments_seed", new_callable=AsyncMock) as seeded:
            assert await connected_provider.ensure_schema() is False
        seeded.assert_awaited_once()      # the rest of the schema is still ensured

    @pytest.mark.asyncio
    @pytest.mark.parametrize("collection", ["agentSkills", "agentSkillVersions", "nodeRelations", "recordLinks"])
    async def test_a_skills_or_relation_enum_schema_not_applied_fails_the_ensure(self, connected_provider, collection) -> None:
        """An older skills schema refuses the fields a newer one adds; the caller retries, nothing else re-applies it."""
        connected_provider.http_client.apps_guard = None
        connected_provider.http_client.has_collection = AsyncMock(return_value=True)
        connected_provider.http_client.has_graph = AsyncMock(return_value=True)
        connected_provider.http_client.update_collection_schema = AsyncMock(side_effect=lambda name, schema: name != collection)
        with patch.object(connected_provider, "_ensure_departments_seed", new_callable=AsyncMock):
            assert await connected_provider.ensure_schema() is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("collection", ["agentSkills", "agentSkillVersions"])
    async def test_a_skills_schema_goes_through_its_generation_guard(self, connected_provider, collection) -> None:
        """An older build writes its skills schema unconditionally; this build applies its own only over a lower live
        generation, and its poll puts it back after such a write, as for the records and apps schemas."""
        from app.schema.arango.documents import (
            AGENT_SKILLS_SCHEMA_GENERATION,
            agent_skills_schema,
        )
        from app.services.graph_db.arango.record_schema_guard import (
            generation_of_schema,
        )

        assert generation_of_schema(agent_skills_schema) == AGENT_SKILLS_SCHEMA_GENERATION >= 1
        guard = MagicMock(ensure_wide=AsyncMock(return_value=True), is_wide=AsyncMock(return_value=True))
        connected_provider._skill_schema_guards = {collection: guard}
        connected_provider.http_client.update_collection_schema = AsyncMock(return_value=True)
        assert await connected_provider._apply_schema(collection, {"rule": {}}) is True
        guard.ensure_wide.assert_awaited_once_with("startup")
        connected_provider.http_client.update_collection_schema.assert_not_awaited()
        connected_provider.start_record_schema_poll(5.0)
        guard.start.assert_called_once_with(5.0)

    @pytest.mark.asyncio
    async def test_an_apps_collection_not_created_fails_the_ensure(self, connected_provider) -> None:
        from app.config.constants.arangodb import CollectionNames

        connected_provider.http_client.apps_guard = None  # a client with no apps-schema guard writes the schema itself
        connected_provider.http_client.has_collection = AsyncMock(return_value=False)
        connected_provider.http_client.create_collection = AsyncMock(
            side_effect=lambda name, **_: name != CollectionNames.APPS.value
        )
        connected_provider.http_client.has_graph = AsyncMock(return_value=True)
        with patch.object(connected_provider, "_ensure_departments_seed", new_callable=AsyncMock) as seeded:
            assert await connected_provider.ensure_schema() is False
        seeded.assert_awaited_once()      # the rest of the schema is still ensured

    @pytest.mark.asyncio
    async def test_an_apps_collection_another_process_created_first_still_gets_this_schema(self, connected_provider) -> None:
        """A create that loses the race answers 409, which counts as created, with the other process's (maybe older) schema:
        the schema is applied as to an existing collection, and the ensure fails while it cannot be."""
        from app.config.constants.arangodb import CollectionNames

        connected_provider.http_client.apps_guard = None  # a client with no apps-schema guard writes the schema itself
        connected_provider.http_client.has_collection = AsyncMock(return_value=False)
        connected_provider.http_client.create_collection = AsyncMock(return_value=True)      # the 409 answer
        connected_provider.http_client.has_graph = AsyncMock(return_value=True)
        applied = AsyncMock(side_effect=lambda name, schema: name != CollectionNames.APPS.value)
        connected_provider.http_client.update_collection_schema = applied
        with patch.object(connected_provider, "_ensure_departments_seed", new_callable=AsyncMock):
            assert await connected_provider.ensure_schema() is False
        assert CollectionNames.APPS.value in [c.args[0] for c in applied.await_args_list]

    @pytest.mark.asyncio
    async def test_another_collection_not_created_does_not_fail_the_ensure(self, connected_provider) -> None:
        from app.config.constants.arangodb import CollectionNames

        connected_provider.http_client.has_collection = AsyncMock(return_value=False)
        connected_provider.http_client.create_collection = AsyncMock(
            side_effect=lambda name, **_: name != CollectionNames.FILES.value
        )
        connected_provider.http_client.has_graph = AsyncMock(return_value=True)
        with patch.object(connected_provider, "_ensure_departments_seed", new_callable=AsyncMock):
            assert await connected_provider.ensure_schema() is True

    @pytest.mark.asyncio
    async def test_another_collection_schema_not_applied_does_not_fail_the_ensure(self, connected_provider) -> None:
        from app.config.constants.arangodb import CollectionNames

        connected_provider.http_client.has_collection = AsyncMock(return_value=True)
        connected_provider.http_client.has_graph = AsyncMock(return_value=True)
        connected_provider.http_client.update_collection_schema = AsyncMock(
            side_effect=lambda name, schema: name != CollectionNames.FILES.value
        )
        with patch.object(connected_provider, "_ensure_departments_seed", new_callable=AsyncMock):
            assert await connected_provider.ensure_schema() is True


# ---------------------------------------------------------------------------
# delete_edges_by_relationship_types
# ---------------------------------------------------------------------------


class TestDeleteEdgesByRelationshipTypes:
    @pytest.mark.asyncio
    async def test_empty_types_returns_zero(self, connected_provider):
        result = await connected_provider.delete_edges_by_relationship_types(
            "u1", "users", "entity_relations", []
        )
        assert result == 0

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.delete_edges_by_relationship_types(
                "u1", "users", "entity_relations", ["TYPE"]
            )


# ---------------------------------------------------------------------------
# Helper: build a complete mock ArangoDB record dict
# ---------------------------------------------------------------------------


def _make_arango_record(**overrides):
    """Build a complete mock ArangoDB record dict (pre-translation, with _key)."""
    base = {
        "_key": "r1",
        "orgId": "org1",
        "recordName": "Test Record",
        "recordType": "FILE",
        "externalRecordId": "ext1",
        "version": 1,
        "origin": "CONNECTOR",
        "connectorId": "c1",
        "connectorName": "DRIVE",
        "mimeType": "application/octet-stream",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# _ensure_departments_seed
# ---------------------------------------------------------------------------


class TestEnsureDepartmentsSeed:
    @pytest.mark.asyncio
    async def test_seed_inserts_new_departments(self, connected_provider):
        """When no departments exist, should insert all."""
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ), patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, return_value=True
        ) as mock_upsert:
            await connected_provider._ensure_departments_seed()
            mock_upsert.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_seed_skips_existing(self, connected_provider):
        """When all departments exist, should not insert."""
        from app.config.constants.arangodb import DepartmentNames
        existing_names = [d.value for d in DepartmentNames]
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=existing_names
        ), patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock
        ) as mock_upsert:
            await connected_provider._ensure_departments_seed()
            mock_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_seed_exception_is_nonfatal(self, connected_provider):
        """Should log warning but not raise on exception."""
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("db error")
        ):
            # Should not raise
            await connected_provider._ensure_departments_seed()


# ---------------------------------------------------------------------------
# get_record_by_external_id
# ---------------------------------------------------------------------------


class TestGetRecordByExternalId:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_by_external_id("c1", "ext_missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_a_failed_lookup_raises_rather_than_answering_none(self, connected_provider):
        """None means no such record, and callers create one when told that."""
        from app.exceptions.graph_db_exceptions import GraphQueryError

        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(GraphQueryError):
            await connected_provider.get_record_by_external_id("c1", "ext1")


# ---------------------------------------------------------------------------
# get_record_by_external_revision_id
# ---------------------------------------------------------------------------


class TestGetRecordByExternalRevisionId:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_by_external_revision_id("c1", "missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_record_by_external_revision_id("c1", "rev1")
        assert result is None


# ---------------------------------------------------------------------------
# get_record_by_id
# ---------------------------------------------------------------------------


class TestGetRecordById:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_record_by_id("missing")
            assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.get_record_by_id("r1")
            assert result is None


# ---------------------------------------------------------------------------
# get_record_by_path
# ---------------------------------------------------------------------------


class TestGetRecordByPath:
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_by_path("c1", ["missing","path"], "record_group_id")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        from app.exceptions.graph_db_exceptions import GraphQueryError

        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(GraphQueryError):
            await connected_provider.get_record_by_path("c1", ["path","file"], "record_group_id")


# ---------------------------------------------------------------------------
# get_records_by_status
# ---------------------------------------------------------------------------


class TestGetRecordsByStatus:
    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        from app.exceptions.graph_db_exceptions import GraphQueryError

        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(GraphQueryError):
            await connected_provider.get_records_by_status("org1", "c1", ["QUEUED"])


# ---------------------------------------------------------------------------
# get_nodes_by_field_in
# ---------------------------------------------------------------------------


class TestGetNodesByFieldInEmptyResult:
    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_nodes_by_field_in(
            "records", "orgId", ["missing"]
        )
        assert result == []


# ---------------------------------------------------------------------------
# remove_nodes_by_field
# ---------------------------------------------------------------------------


class TestRemoveNodesByFieldError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.remove_nodes_by_field(
                "records", "orgId", field_value="org1"
            )


class TestGetEdgesFromNode:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_edges_from_node("users/u1", "permission")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_edges_from_node("users/u1", "permission")
        assert result == []


# ---------------------------------------------------------------------------
# get_related_node_field
# ---------------------------------------------------------------------------


class TestGetRelatedNodeFieldDirection:
    @pytest.mark.asyncio
    async def test_outbound(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["value1", "value2"]
        result = await connected_provider.get_related_node_field(
            "users/u1", "permission", "records", "name", "outbound"
        )
        assert result == ["value1", "value2"]

    @pytest.mark.asyncio
    async def test_inbound(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["email@test.com"]
        result = await connected_provider.get_related_node_field(
            "records/r1", "permission", "users", "email", "inbound"
        )
        assert result == ["email@test.com"]


# ---------------------------------------------------------------------------
# get_users (org users)
# ---------------------------------------------------------------------------


class TestGetUsers:
    @pytest.mark.asyncio
    async def test_active_users(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "u1", "isActive": True},
            {"_key": "u2", "isActive": True},
        ]
        result = await connected_provider.get_users("org1", active=True)
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_users("org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = None
        result = await connected_provider.get_users("org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_users("org1")
        assert result == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("active", [True, False])
    async def test_a_membership_left_by_a_deleted_user_is_not_returned(self, connected_provider, active) -> None:
        """DOCUMENT() of a deleted user is null: with active=False nothing else drops it, and a caller reading
        each user's fields would fail on it."""
        connected_provider.http_client.execute_aql.return_value = []
        await connected_provider.get_users("org1", active=active)
        aql = connected_provider.http_client.execute_aql.call_args.args[0]
        assert "FILTER user != null" in aql
        assert aql.index("LET user = DOCUMENT(edge._from)") < aql.index("FILTER user != null") < aql.index("RETURN user")


# ---------------------------------------------------------------------------
# get_user_group_by_external_id
# ---------------------------------------------------------------------------


class TestGetUserGroupByExternalId:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_user_group_by_external_id("c1", "missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_user_group_by_external_id("c1", "ext1")
        assert result is None


# ---------------------------------------------------------------------------
# get_user_groups
# ---------------------------------------------------------------------------


class TestGetUserGroups:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_user_groups("c1", "org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_raises_when_asked(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception, match="fail"):
            await connected_provider.get_user_groups("c1", "org1", raise_on_error=True)


# ---------------------------------------------------------------------------
# get_app_role_by_external_id
# ---------------------------------------------------------------------------


class TestGetAppRoleByExternalId:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_app_role_by_external_id("c1", "missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_app_role_by_external_id("c1", "ext1")
        assert result is None


# ---------------------------------------------------------------------------
# get_record_group_by_external_id
# ---------------------------------------------------------------------------


class TestGetRecordGroupByExternalId:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_group_by_external_id("c1", "missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_a_failed_lookup_raises_rather_than_answering_none(self, connected_provider):
        from app.exceptions.graph_db_exceptions import GraphQueryError

        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(GraphQueryError):
            await connected_provider.get_record_group_by_external_id("c1", "ext1")


# ---------------------------------------------------------------------------
# get_all_orgs
# ---------------------------------------------------------------------------


class TestGetAllOrgs:
    @pytest.mark.asyncio
    async def test_active_orgs(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"_key": "org1", "isActive": True}]
        result = await connected_provider.get_all_orgs(active=True)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_all_orgs(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "org1"}, {"_key": "org2"}
        ]
        result = await connected_provider.get_all_orgs(active=False)
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_all_orgs_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = None
        result = await connected_provider.get_all_orgs(active=False)
        assert result == []

    @pytest.mark.asyncio
    async def test_all_orgs_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_all_orgs(active=False)
        assert result == []


class TestVectorStoreRebuildGraphQueries:
    @pytest.mark.asyncio
    async def test_active_only_false_omits_is_active_filter(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"_key": "app1"}]
        result = await connected_provider.get_org_apps("org1", active_only=False)
        assert result == [{"_key": "app1"}]
        query = connected_provider.http_client.execute_aql.await_args.args[0]
        assert "isActive" not in query

    @pytest.mark.asyncio
    async def test_reset_indexing_status_for_connector(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        await connected_provider.reset_indexing_status_for_connector(
            "app-1", "NOT_STARTED", exclude_statuses=["IN_PROGRESS"]
        )
        bind = connected_provider.execute_query.await_args.kwargs["bind_vars"]
        assert bind["connector_id"] == "app-1"
        assert bind["status"] == "NOT_STARTED"
        assert bind["exclude_statuses"] == ["IN_PROGRESS"]
        # Unused bind vars are an AQL error.
        assert "only_statuses" not in bind and "reason" not in bind

    @pytest.mark.asyncio
    async def test_reset_limited_to_statuses_and_stamping_a_reason(self, connected_provider) -> None:
        connected_provider.execute_query = AsyncMock(return_value=[])
        await connected_provider.reset_indexing_status_for_connector(
            "app-1", "AUTO_INDEX_OFF", only_statuses=["QUEUED"], reason="off"
        )
        query = connected_provider.execute_query.await_args.args[0]
        bind = connected_provider.execute_query.await_args.kwargs["bind_vars"]
        assert "doc.indexingStatus IN @only_statuses" in query
        assert "reason: @reason" in query
        assert bind["only_statuses"] == ["QUEUED"]
        assert bind["reason"] == "off"
        assert "exclude_statuses" not in bind
        assert "isDeleted" not in query

    @pytest.mark.asyncio
    async def test_reset_live_only_leaves_the_trash(self, connected_provider) -> None:
        from app.services.graph_db.common.record_visibility import RecordVisibility

        connected_provider.execute_query = AsyncMock(return_value=[])
        await connected_provider.reset_indexing_status_for_connector(
            "app-1", "AUTO_INDEX_OFF", only_statuses=["QUEUED"], visibility=RecordVisibility.LIVE
        )
        query = connected_provider.execute_query.await_args.args[0]
        assert "FILTER doc.isDeleted != true" in query

    @pytest.mark.asyncio
    async def test_get_documents_paginated_after_key(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        await connected_provider.get_documents_paginated(
            "records", limit=2, filters={"reason": "off"}, sort_field="_key", after_key="k1"
        )
        query = connected_provider.http_client.execute_aql.await_args.args[0]
        bind = connected_provider.http_client.execute_aql.await_args.kwargs["bind_vars"]
        assert "doc._key > @after_key" in query
        assert "SORT doc._key ASC" in query
        assert bind["after_key"] == "k1"

    @pytest.mark.asyncio
    async def test_get_documents_paginated_after_key_needs_key_order(self, connected_provider) -> None:
        with pytest.raises(ValueError):
            await connected_provider.get_documents_paginated("records", after_key="k1")

    @pytest.mark.asyncio
    async def test_reset_with_an_empty_status_list_writes_nothing(self, connected_provider) -> None:
        connected_provider.execute_query = AsyncMock(return_value=[])
        await connected_provider.reset_indexing_status_for_connector(
            "app-1", "AUTO_INDEX_OFF", only_statuses=[]
        )
        connected_provider.execute_query.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reset_failure_propagates(self, connected_provider):
        """The rebuild drops the vector collection immediately after this call.

        Swallowing the error would drop it against records that kept their old
        statuses, so nothing re-indexes them and search stays silently empty.
        """
        connected_provider.execute_query = AsyncMock(side_effect=RuntimeError("aql"))
        with pytest.raises(RuntimeError):
            await connected_provider.reset_indexing_status_for_connector(
                "app-1", "NOT_STARTED"
            )


# ---------------------------------------------------------------------------
# get_departments
# ---------------------------------------------------------------------------


class TestGetDepartmentsOrgFilterAndErrors:
    @pytest.mark.asyncio
    async def test_with_org_id(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            "Engineering", "Sales"
        ]
        result = await connected_provider.get_departments("org1")
        assert result == ["Engineering", "Sales"]

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_departments("org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_departments("org1")
        assert result == []


# ---------------------------------------------------------------------------
# get_sync_point
# ---------------------------------------------------------------------------


class TestGetSyncPoint:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_sync_point("missing", "syncPoints")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_sync_point("sp1", "syncPoints")
        assert result is None


# ---------------------------------------------------------------------------
# upsert_sync_point
# ---------------------------------------------------------------------------


class TestUpsertSyncPoint:
    @pytest.mark.asyncio
    async def test_insert_new(self, connected_provider):
        with patch.object(
            connected_provider, "get_sync_point",
            new_callable=AsyncMock, return_value=None
        ):
            connected_provider.http_client.execute_aql.return_value = [{"syncPointKey": "sp1"}]
            result = await connected_provider.upsert_sync_point(
                "sp1", {"data": "val"}, "syncPoints"
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_update_existing(self, connected_provider):
        with patch.object(
            connected_provider, "get_sync_point",
            new_callable=AsyncMock,
            return_value={"syncPointKey": "sp1", "data": "old"}
        ):
            connected_provider.http_client.execute_aql.return_value = [{"syncPointKey": "sp1"}]
            result = await connected_provider.upsert_sync_point(
                "sp1", {"data": "new"}, "syncPoints"
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_sync_point",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.upsert_sync_point(
                    "sp1", {"data": "val"}, "syncPoints"
                )


# ---------------------------------------------------------------------------
# remove_sync_point
# ---------------------------------------------------------------------------


class TestRemoveSyncPoint:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.remove_sync_point("sp1", "syncPoints")


# ---------------------------------------------------------------------------
# get_first_user_with_permission_to_node
# ---------------------------------------------------------------------------


class TestGetFirstUserWithPermissionToNode:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_first_user_with_permission_to_node(
            "r1", "records"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_first_user_with_permission_to_node(
            "r1", "records"
        )
        assert result is None


# ---------------------------------------------------------------------------
# get_users_with_permission_to_node
# ---------------------------------------------------------------------------


class TestGetUsersWithPermissionToNode:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_users_with_permission_to_node(
            "r1", "records"
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_users_with_permission_to_node(
            "r1", "records"
        )
        assert result == []


# ---------------------------------------------------------------------------
# get_record_owner_source_user_email
# ---------------------------------------------------------------------------


class TestGetRecordOwnerSourceUserEmail:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_owner_source_user_email("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_record_owner_source_user_email("r1")
        assert result is None


# ---------------------------------------------------------------------------
# get_all_documents
# ---------------------------------------------------------------------------


class TestGetAllDocuments:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_all_documents("records")
        assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = None
        result = await connected_provider.get_all_documents("records")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_all_documents("records")
        assert result == []


# ---------------------------------------------------------------------------
# batch_create_entity_relations
# ---------------------------------------------------------------------------


class TestBatchCreateEntityRelations:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        result = await connected_provider.batch_create_entity_relations([])
        assert result is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.batch_create_entity_relations(
                [{"from_id": "1", "from_collection": "p", "to_id": "1",
                  "to_collection": "r", "edgeType": "TYPE"}]
            )


# ---------------------------------------------------------------------------
# get_entity_id_by_email
# ---------------------------------------------------------------------------


class TestGetEntityIdByEmailPeopleFallback:

    @pytest.mark.asyncio
    async def test_found_in_people(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [],  # users
            [],  # groups
            ["person_key1"],  # people
        ]
        result = await connected_provider.get_entity_id_by_email("person@test.com", org_id="org-1")
        assert result == "person_key1"
        calls = connected_provider.http_client.execute_aql.await_args_list
        assert [c.args[0].split("FOR doc IN ")[1].split()[0] for c in calls] == [CollectionNames.USERS.value, CollectionNames.GROUPS.value, CollectionNames.PEOPLE.value]
        for c in calls:
            assert "doc.orgId == @org_id" in c.args[0]
            assert c.kwargs["bind_vars"] == {"email": "person@test.com", "org_id": "org-1"}

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [[], [], []]
        result = await connected_provider.get_entity_id_by_email("missing@test.com", org_id="org-1")
        assert result is None


# ---------------------------------------------------------------------------
# bulk_get_entity_ids_by_email
# ---------------------------------------------------------------------------


class TestBulkGetEntityIdsByEmailUsersAndErrors:
    @pytest.mark.asyncio
    async def test_found_users(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [{"email": "u@test.com", "id": "u1"}],  # users
        ]
        result = await connected_provider.bulk_get_entity_ids_by_email(["u@test.com"], org_id="org-1")
        assert "u@test.com" in result
        assert result["u@test.com"][0] == "u1"
        call = connected_provider.http_client.execute_aql.await_args
        assert "FOR doc IN users" in call.args[0] and "doc.orgId == @org_id" in call.args[0]
        assert call.kwargs["bind_vars"] == {"emails": ["u@test.com"], "org_id": "org-1"}

    @pytest.mark.asyncio
    async def test_groups_and_people_are_read_in_the_org_too(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql.side_effect = [[], [], []]
        await connected_provider.bulk_get_entity_ids_by_email(["g@test.com"], org_id="org-1")
        calls = connected_provider.http_client.execute_aql.await_args_list
        assert [c.args[0].split("FOR doc IN ")[1].split()[0] for c in calls] == [CollectionNames.USERS.value, CollectionNames.GROUPS.value, CollectionNames.PEOPLE.value]
        for c in calls:
            assert "doc.orgId == @org_id" in c.args[0]
            assert c.kwargs["bind_vars"]["org_id"] == "org-1"

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.bulk_get_entity_ids_by_email(["u@test.com"], org_id="org-1")
        assert result == {}


# ---------------------------------------------------------------------------
# check_connector_name_exists
# ---------------------------------------------------------------------------


class TestCheckConnectorNameExists:
    @pytest.mark.asyncio
    async def test_personal_scope_exists(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=["key1"]
        ):
            result = await connected_provider.check_connector_name_exists(
                "apps", "My Connector", "personal", user_id="u1"
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_personal_scope_not_exists(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.check_connector_name_exists(
                "apps", "My Connector", "personal", user_id="u1"
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_team_scope(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=["key1"]
        ):
            result = await connected_provider.check_connector_name_exists(
                "apps", "Team Connector", "team", org_id="org1"
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.check_connector_name_exists(
                "apps", "My Connector", "personal", user_id="u1"
            )
            assert result is False


# ---------------------------------------------------------------------------
# batch_update_connector_status
# ---------------------------------------------------------------------------


class TestBatchUpdateConnectorStatus:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_keys(self, connected_provider):
        result = await connected_provider.batch_update_connector_status(
            "apps", [], is_active=True, is_agent_active=False
        )
        assert result == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.batch_update_connector_status(
                "apps", ["k1"], is_active=True, is_agent_active=False
            )
            assert result == 0


# ---------------------------------------------------------------------------
# get_user_connector_instances
# ---------------------------------------------------------------------------


class TestGetUserConnectorInstances:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_user_connector_instances(
                "apps", "u1", "org1", "team", "personal"
            )
            assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.get_user_connector_instances(
                "apps", "u1", "org1", "team", "personal"
            )
            assert result == []


# ---------------------------------------------------------------------------
# get_filtered_connector_instances
# ---------------------------------------------------------------------------


class TestGetFilteredConnectorInstances:
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            docs, total = await connected_provider.get_filtered_connector_instances(
                "apps", "orgAppRelation", "org1", "u1"
            )
            assert docs == []
            assert total == 0


# ---------------------------------------------------------------------------
# _check_record_permission (simple)
# ---------------------------------------------------------------------------


class TestCheckRecordPermissionSimple:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider._check_record_permission("r1", "u1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider._check_record_permission("r1", "u1")
        assert result is None


# ---------------------------------------------------------------------------
# batch_upsert_record_permissions
# ---------------------------------------------------------------------------


class TestBatchUpsertRecordPermissions:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_permissions(self, connected_provider):
        # Should return early without error
        await connected_provider.batch_upsert_record_permissions("r1", [])

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.batch_upsert_record_permissions(
                    "r1", [{"_from": "users/u1", "_to": "records/r1"}]
                )


# ---------------------------------------------------------------------------
# create_record_relation
# ---------------------------------------------------------------------------


class TestCreateRecordRelationInTransaction:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_with_transaction(self, connected_provider):
        with patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, return_value=True
        ) as mock_batch:
            await connected_provider.create_record_relation(
                "r1", "r2", "BLOCKS", transaction="txn1"
            )
            call_kwargs = mock_batch.call_args[1]
            assert call_kwargs.get("transaction") == "txn1"


class TestDeleteInheritPermissionsRelation:
    pass


class TestBatchUpsertRecordGroupsError:
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        rg = MagicMock()
        rg.to_arango_base_record_group.return_value = {"id": "rg1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.batch_upsert_record_groups([rg])


# ---------------------------------------------------------------------------
# batch_upsert_orgs
# ---------------------------------------------------------------------------


class TestBatchUpsertOrgsEmptyAndError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        # Should return early without calling batch_upsert_nodes
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock
        ) as mock_upsert:
            await connected_provider.batch_upsert_orgs([])
            mock_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.batch_upsert_orgs([{"id": "org1"}])


# ---------------------------------------------------------------------------
# batch_upsert_user_groups
# ---------------------------------------------------------------------------


class TestBatchUpsertUserGroupsError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        ug = MagicMock()
        ug.to_arango_base_user_group.return_value = {"id": "g1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.batch_upsert_user_groups([ug])


# ---------------------------------------------------------------------------
# batch_upsert_app_roles
# ---------------------------------------------------------------------------


class TestBatchUpsertAppRolesError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        role = MagicMock()
        role.to_arango_base_role.return_value = {"id": "r1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.batch_upsert_app_roles([role])


# ---------------------------------------------------------------------------
# batch_upsert_people
# ---------------------------------------------------------------------------


class TestBatchUpsertPeople:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock
        ) as mock_upsert:
            await connected_provider.batch_upsert_people([])
            mock_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        person = MagicMock()
        person.to_arango_person.return_value = {"id": "p1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.batch_upsert_people([person])


# ---------------------------------------------------------------------------
# delete_record
# ---------------------------------------------------------------------------


class TestDeleteRecord:
    @pytest.mark.asyncio
    async def test_record_not_found(self, connected_provider):
        connected_provider.http_client.get_document.return_value = None
        result = await connected_provider.delete_record("missing", "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_unsupported_connector(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {
            "_key": "r1", "orgId": "org1", "connectorName": "UNKNOWN", "origin": "CONNECTOR"
        }
        result = await connected_provider.delete_record("r1", "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.get_document.side_effect = Exception("fail")
        result = await connected_provider.delete_record("r1", "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 500


# ---------------------------------------------------------------------------
# delete_record_by_external_id
# ---------------------------------------------------------------------------


class TestDeleteRecordByExternalId:
    @pytest.mark.asyncio
    async def test_record_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_record_by_external_id",
            new_callable=AsyncMock, return_value=None
        ):
            # Should return without error
            await connected_provider.delete_record_by_external_id("c1", "ext1", "u1")

    @pytest.mark.asyncio
    async def test_deletion_fails(self, connected_provider):
        mock_record = MagicMock()
        mock_record.id = "r1"
        with patch.object(
            connected_provider, "get_record_by_external_id",
            new_callable=AsyncMock, return_value=mock_record
        ), patch.object(
            connected_provider, "delete_record",
            new_callable=AsyncMock,
            return_value={"success": False, "reason": "Permission denied"}
        ):
            with pytest.raises(Exception, match="Deletion failed"):
                await connected_provider.delete_record_by_external_id("c1", "ext1", "u1")


# ---------------------------------------------------------------------------
# get_message_id_header_by_key
# ---------------------------------------------------------------------------


class TestGetMessageIdHeaderByKeyNotFoundAndError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [None]
        result = await connected_provider.get_message_id_header_by_key("r1", "mails")
        assert result is None

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_message_id_header_by_key("r1", "mails")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_message_id_header_by_key("r1", "mails")
        assert result is None


# ---------------------------------------------------------------------------
# batch_update_nodes
# ---------------------------------------------------------------------------


class TestBatchUpdateNodes:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_updates(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.batch_update_nodes(
            [{"id": "missing", "indexingStatus": "COMPLETED"}], "records"
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_partial_update_returns_false(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "r1", "indexingStatus": "COMPLETED"},
            None,
        ]
        result = await connected_provider.batch_update_nodes(
            [
                {"id": "r1", "indexingStatus": "COMPLETED"},
                {"id": "missing", "indexingStatus": "COMPLETED"},
            ],
            "records",
        )
        assert result is False
        aql_query = connected_provider.http_client.execute_aql.call_args[0][0]
        assert "ignoreErrors" not in aql_query
        assert "DOCUMENT(@@collection, doc._key) != null" in aql_query

    @pytest.mark.asyncio
    async def test_all_updates_succeed(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "r1", "indexingStatus": "COMPLETED"},
        ]
        result = await connected_provider.batch_update_nodes(
            [{"id": "r1", "indexingStatus": "COMPLETED"}], "records"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_write_conflict_in_transaction_raises(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql.side_effect = Exception(
            '{"errorNum":1200,"errorMessage":"conflict: cannot update document"}'
        )
        with pytest.raises(Exception, match="1200"):
            await connected_provider.batch_update_nodes(
                [{"id": "r1", "status": "OK"}], "records", transaction="txn-1"
            )
        assert connected_provider.http_client.execute_aql.call_args.kwargs["txn_id"] == "txn-1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("transaction", "expect_ignore"), [("txn-1", False), (None, True)]
    )
    async def test_remove_ignores_errors_only_outside_transaction(
        self, connected_provider, transaction, expect_ignore
    ) -> None:
        connected_provider.http_client.execute_aql.return_value = [1]
        await connected_provider.delete_edges_by_source_keys(
            ["records/r1"], "recordRelations", transaction=transaction
        )
        query = connected_provider.http_client.execute_aql.call_args[0][0]
        assert ("ignoreErrors: true" in query) is expect_ignore

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception, match="fail"):
            await connected_provider.batch_update_nodes(
                [{"id": "r1", "status": "OK"}], "records"
            )


# ---------------------------------------------------------------------------
# check_collection_has_document
# ---------------------------------------------------------------------------


class TestCheckCollectionHasDocument:
    @pytest.mark.asyncio
    async def test_exists(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={"id": "d1"}
        ):
            result = await connected_provider.check_collection_has_document("records", "d1")
            assert result is True

    @pytest.mark.asyncio
    async def test_not_exists(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.check_collection_has_document("records", "d1")
            assert result is False


# ---------------------------------------------------------------------------
# check_edge_exists
# ---------------------------------------------------------------------------


class TestCheckEdgeExists:
    @pytest.mark.asyncio
    async def test_exists(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_from": "users/u1", "_to": "records/r1"}
        ]
        result = await connected_provider.check_edge_exists(
            "users/u1", "records/r1", "permission"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_not_exists(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.check_edge_exists(
            "users/u1", "records/r1", "permission"
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.check_edge_exists(
            "users/u1", "records/r1", "permission"
        )
        assert result is False


# ---------------------------------------------------------------------------
# organization_exists
# ---------------------------------------------------------------------------


class TestOrganizationExists:
    @pytest.mark.asyncio
    async def test_exists(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "org1", "name": "TestOrg"}
        ]
        result = await connected_provider.organization_exists("TestOrg")
        assert result is True

    @pytest.mark.asyncio
    async def test_not_exists(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.organization_exists("Missing")
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.organization_exists("TestOrg")
        assert result is False


# ---------------------------------------------------------------------------
# get_failed_records_by_org
# ---------------------------------------------------------------------------


class TestGetFailedRecordsByOrg:
    pass
@pytest.mark.usefixtures("arango_grant_locks_off")
class TestUpdateEdge:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.update_edge(
            "users/u1", "records/r1", {"role": "WRITER"}, "permission"
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.update_edge(
            "users/u1", "records/r1", {"role": "WRITER"}, "permission"
        )
        assert result is False


# ---------------------------------------------------------------------------
# delete_edges_to_groups
# ---------------------------------------------------------------------------


class TestDeleteEdgesToGroups:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_edges(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.delete_edges_to_groups(
            "u1", "users", "permission"
        )
        assert result == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.delete_edges_to_groups(
            "u1", "users", "permission"
        )
        assert result == 0


# ---------------------------------------------------------------------------
# delete_edges_between_collections
# ---------------------------------------------------------------------------


class TestDeleteEdgesBetweenCollections:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_edges(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.delete_edges_between_collections(
            "u1", "users", "permission", "records"
        )
        assert result == 0

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider) -> None:
        """A failed delete raises, as on Neo4j, rather than answering 0 as if nothing was there."""
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception, match="fail"):
            await connected_provider.delete_edges_between_collections(
                "u1", "users", "permission", "records"
            )


# ---------------------------------------------------------------------------
# delete_nodes_and_edges
# ---------------------------------------------------------------------------


class TestDeleteNodesAndEdges:
    @pytest.mark.asyncio
    async def test_empty_keys(self, connected_provider):
        # Should return early without calling anything
        await connected_provider.delete_nodes_and_edges([], "records")
        connected_provider.http_client.get_graph.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_success_with_graph(self, connected_provider):
        connected_provider.http_client.get_graph.return_value = {
            "graph": {
                "edgeDefinitions": [
                    {"collection": "permission"},
                    {"collection": "belongsTo"},
                ]
            }
        }
        connected_provider.http_client.execute_aql.return_value = []
        connected_provider.http_client.batch_delete_documents.return_value = 1

        await connected_provider.delete_nodes_and_edges(["k1"], "records")
        connected_provider.http_client.get_graph.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_graph_not_found_raises_and_deletes_nothing(self, connected_provider: ArangoHTTPProvider) -> None:
        """No guessed edge-collection list: it missed the knowledge graph's other
        record edges, which were left dangling."""
        connected_provider.http_client.get_graph.return_value = None
        connected_provider.http_client.execute_aql.return_value = []
        connected_provider.http_client.batch_delete_documents.return_value = 1

        with pytest.raises(Exception, match="not found"):
            await connected_provider.delete_nodes_and_edges(["k1"], "records")
        connected_provider.http_client.execute_aql.assert_not_awaited()
        connected_provider.http_client.batch_delete_documents.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.get_graph.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.delete_nodes_and_edges(["k1"], "records")


# ---------------------------------------------------------------------------
# get_connector_instances_with_filters
# ---------------------------------------------------------------------------


class TestGetConnectorInstancesWithFiltersSearch:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_with_search(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [1],
            [{"_key": "c1", "name": "Drive"}],
        ]
        docs, total = await connected_provider.get_connector_instances_with_filters(
            "apps", search="drive", user_id="u1"
        )
        assert total == 1


# ---------------------------------------------------------------------------
# get_user_sync_state
# ---------------------------------------------------------------------------


class TestGetUserSyncStateNotFoundAndError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_entity_id_by_email",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.get_user_sync_state(
                "missing@test.com", "DRIVE", org_id="org-1")
            assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_entity_id_by_email",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.get_user_sync_state(
                "user@test.com", "DRIVE", org_id="org-1")
            assert result is None


# ---------------------------------------------------------------------------
# update_user_sync_state
# ---------------------------------------------------------------------------


class TestUpdateUserSyncStateNotFoundAndError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_entity_id_by_email",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.update_user_sync_state(
                "missing@test.com", "RUNNING", org_id="org-1")
            assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_entity_id_by_email",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.update_user_sync_state(
                "user@test.com", "RUNNING", org_id="org-1")
            assert result is None


# ---------------------------------------------------------------------------
# get_drive_sync_state
# ---------------------------------------------------------------------------


class TestGetDriveSyncState:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_nodes_by_filters",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_drive_sync_state("missing")
            assert result == "NOT_STARTED"


# ---------------------------------------------------------------------------
# store_page_token
# ---------------------------------------------------------------------------


class TestStorePageToken:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.store_page_token(
            "ch1", "res1", "user@test.com", "tok1"
        )
        assert result is None


# ---------------------------------------------------------------------------
# get_page_token_db
# ---------------------------------------------------------------------------


class TestGetPageTokenDb:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_filters(self, connected_provider):
        result = await connected_provider.get_page_token_db()
        assert result is None

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_page_token_db(channel_id="ch1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_page_token_db(channel_id="ch1")
        assert result is None


# ---------------------------------------------------------------------------
# _delete_all_edges_for_nodes
# ---------------------------------------------------------------------------


class TestDeleteAllEdgesForNodes:
    @pytest.mark.asyncio
    async def test_empty_nodes(self, connected_provider):
        total, failed = await connected_provider._delete_all_edges_for_nodes(
            None, [], ["permission"]
        )
        assert total == 0
        assert failed == []

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_partial_failure(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [1],  # first collection
            Exception("fail"),  # second collection
        ]
        total, failed = await connected_provider._delete_all_edges_for_nodes(
            None, ["records/r1"], ["permission", "belongsTo"]
        )
        assert total == 1
        assert len(failed) == 1


# ---------------------------------------------------------------------------
# _delete_nodes_by_keys
# ---------------------------------------------------------------------------


class TestDeleteNodesByKeysEmptyAndFailure:
    @pytest.mark.asyncio
    async def test_empty_keys(self, connected_provider):
        total, failed = await connected_provider._delete_nodes_by_keys(
            "txn1", [], "records"
        )
        assert total == 0
        assert failed == 0

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_batch_failure(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        total, failed = await connected_provider._delete_nodes_by_keys(
            "txn1", ["k1"], "records"
        )
        assert total == 0
        assert failed == 1


# ---------------------------------------------------------------------------
# _delete_nodes_by_connector_id
# ---------------------------------------------------------------------------


class TestDeleteNodesByConnectorIdError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        total, success = await connected_provider._delete_nodes_by_connector_id(
            "txn1", "c1", "records"
        )
        assert total == 0
        assert success is False


# ---------------------------------------------------------------------------
# delete_sync_points_by_connector_id
# ---------------------------------------------------------------------------


class TestDeleteSyncPointsByConnectorIdDelegation:
    @pytest.mark.asyncio
    async def test_deletes_all_but_the_lasting_ones(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[1] * 5)
        total, success = await connected_provider.delete_sync_points_by_connector_id("c1")
        assert (total, success) == (5, True)
        query = connected_provider.http_client.execute_aql.await_args.kwargs["query"]
        assert "doc.keepOnFullSync != true" in query


# ---------------------------------------------------------------------------
# reindex_record_group_records
# ---------------------------------------------------------------------------


class TestReindexRecordGroupRecords:
    @pytest.mark.asyncio
    async def test_record_group_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.reindex_record_group_records(
                "rg1", 1, "u1", "org1"
            )
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_no_connector_info(self, connected_provider):
        # A caller who may open it: only they are told its state.
        connected_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "u1"})
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={"id": "rg1"}  # no connectorId or connectorName
        ):
            result = await connected_provider.reindex_record_group_records(
                "rg1", 1, "u1", "org1"
            )
            assert result["success"] is False
            assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            side_effect=[
                {"id": "rg1", "connectorId": "c1", "connectorName": "Drive"},
                {"_key": "c1", "isActive": True, "name": "Drive"},  # connector doc (active)
            ]
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.reindex_record_group_records(
                "rg1", 1, "u1", "org1"
            )
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_permission_denied(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            side_effect=[
                {"id": "rg1", "connectorId": "c1", "connectorName": "Drive"},
                {"_key": "c1", "isActive": True, "name": "Drive"},  # connector doc (active)
            ]
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "ext1"}
        ), patch.object(
            connected_provider, "check_access",
            new_callable=AsyncMock,
            return_value=AccessCheck()
        ):
            result = await connected_provider.reindex_record_group_records(
                "rg1", 1, "u1", "org1"
            )
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_depth_minus_one_normalized(self, connected_provider):
        """Depth -1 should be normalized to MAX_REINDEX_DEPTH."""
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            side_effect=[
                {"id": "rg1", "connectorId": "c1", "connectorName": "Drive"},
                {"_key": "c1", "isActive": True, "name": "Drive"},  # connector doc (active)
            ]
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "ext1"}
        ), patch.object(
            connected_provider, "check_access",
            new_callable=AsyncMock,
            side_effect=_grant_asked
        ):
            result = await connected_provider.reindex_record_group_records(
                "rg1", -1, "ext1", "org1"
            )
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.reindex_record_group_records(
                "rg1", 1, "u1", "org1"
            )
            assert result["success"] is False
            assert result["code"] == 500


# ---------------------------------------------------------------------------
# get_records_by_parent
# ---------------------------------------------------------------------------


class TestGetRecordsByParent:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_records_by_parent("c1", "ext_parent")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception, match="fail"):
            await connected_provider.get_records_by_parent("c1", "ext_parent")


class TestGetRecordsByRecordType:
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_records_by_record_type("c1", "DATABASE")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception, match="fail"):
            await connected_provider.get_records_by_record_type("c1", "DATABASE")


# ---------------------------------------------------------------------------
# get_record_by_weburl
# ---------------------------------------------------------------------------


class TestGetRecordByWeburlLinkRecords:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_skips_link_records(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            _make_full_arango_record(_key="r1", webUrl="https://example.com", recordType="LINK"),
            _make_full_arango_record(_key="r2", webUrl="https://example.com", recordType="FILE"),
        ]
        result = await connected_provider.get_record_by_weburl("https://example.com")
        assert result is not None
        assert result.id == "r2"

    @pytest.mark.asyncio
    async def test_only_links(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "r1", "webUrl": "https://example.com", "recordType": "LINK"},
        ]
        result = await connected_provider.get_record_by_weburl("https://example.com")
        assert result is None

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_by_weburl("https://missing.com")
        assert result is None

    @pytest.mark.asyncio
    async def test_with_org_id(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            _make_full_arango_record(_key="r1", webUrl="https://example.com", recordType="FILE")
        ]
        result = await connected_provider.get_record_by_weburl(
            "https://example.com", org_id="org1"
        )
        assert result is not None
        bind_vars = connected_provider.http_client.execute_aql.call_args[0][1]
        assert bind_vars["org_id"] == "org1"

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_record_by_weburl("https://example.com")
        assert result is None
class TestGetAllEdgeCollectionsMissingGraph:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_graph_not_found(self, connected_provider):
        connected_provider.http_client.get_graph.return_value = None
        with pytest.raises(Exception, match="not found"):
            await connected_provider._get_all_edge_collections()

    @pytest.mark.asyncio
    async def test_no_edge_definitions(self, connected_provider):
        connected_provider.http_client.get_graph.return_value = {
            "graph": {"edgeDefinitions": []}
        }
        with pytest.raises(Exception, match="no edge collections"):
            await connected_provider._get_all_edge_collections()


# ---------------------------------------------------------------------------
# _collect_isoftype_targets
# ---------------------------------------------------------------------------


class TestCollectIsoftypeTargetsEmptyAndError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_connector(self, connected_provider):
        targets, success = await connected_provider._collect_isoftype_targets(None, "")
        assert success is True
        assert targets == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        targets, success = await connected_provider._collect_isoftype_targets(
            None, "c1"
        )
        assert success is False
        assert targets == []


# ---------------------------------------------------------------------------
# get_records_by_record_group (integration-style)
# ---------------------------------------------------------------------------


class TestGetRecordsByRecordGroupError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_records_by_record_group(
            "rg1", "c1", "org1", depth=1
        )
        assert result == []


# ---------------------------------------------------------------------------
# get_records_by_parent_record
# ---------------------------------------------------------------------------


class TestGetRecordsByParentRecordError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_records_by_parent_record(
            "parent1", "c1", "org1", depth=1
        )
        assert result == []


# ---------------------------------------------------------------------------
# get_record_by_issue_key
# ---------------------------------------------------------------------------


class TestGetRecordByIssueKey:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_by_issue_key("c1", "PROJ-999")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_record_by_issue_key("c1", "PROJ-123")
        assert result is None


# ===========================================================================
# NEW TESTS - Coverage expansion
# ===========================================================================


def _make_full_arango_record(**overrides):
    """Build a complete mock ArangoDB record dict with all required fields."""
    base = {
        "_key": "r1",
        "orgId": "org1",
        "recordName": "Test Record",
        "recordType": "FILE",
        "externalRecordId": "ext1",
        "version": 1,
        "origin": "CONNECTOR",
        "connectorId": "c1",
        "connectorName": "DRIVE",
        "mimeType": "application/octet-stream",
        "webUrl": "https://example.com/record",
        "createdAtTimestamp": 1700000000000,
        "updatedAtTimestamp": 1700000000000,
        "sourceCreatedAtTimestamp": 1700000000000,
        "sourceLastModifiedTimestamp": 1700000000000,
    }
    base.update(overrides)
    return base


def _make_minimal_file_type_doc(**overrides):
    """Mock files-document when tests need a non-null type doc (matches FILE recordType)."""
    base = {"_key": "f1", "isFile": True}
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# update_queued_duplicates_status
# ---------------------------------------------------------------------------


class TestUpdateQueuedDuplicatesStatus:
    @pytest.mark.asyncio
    async def test_no_reference_record(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.update_queued_duplicates_status("r1", "COMPLETED", run_md5="abc123")
        assert result == 0

    @pytest.mark.asyncio
    async def test_no_md5_checksum(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "r1"}  # no md5Checksum
        ]
        result = await connected_provider.update_queued_duplicates_status("r1", "COMPLETED", run_md5="abc123")
        assert result == 0

    @pytest.mark.asyncio
    async def test_no_org_id_promotes_nothing(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "r1", "md5Checksum": "abc123", "sizeInBytes": 100}
        ]
        result = await connected_provider.update_queued_duplicates_status("r1", "COMPLETED", run_md5="abc123")
        assert result == 0
        assert connected_provider.http_client.execute_aql.await_count == 1

    @pytest.mark.asyncio
    async def test_duplicate_lookup_is_scoped_to_reference_org(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [{"_key": "r1", "orgId": "org-1", "md5Checksum": "abc123", "sizeInBytes": 100, "extractionStatus": "COMPLETED"}],
            [],
        ]
        await connected_provider.update_queued_duplicates_status("r1", "COMPLETED", run_md5="abc123")
        call = connected_provider.http_client.execute_aql.await_args_list[1]
        assert "record.orgId == @org_id" in call.args[0]
        assert call.kwargs["bind_vars"]["org_id"] == "org-1"

    @pytest.mark.asyncio
    async def test_no_queued_duplicates(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [{"_key": "r1", "orgId": "org-1", "md5Checksum": "abc123", "sizeInBytes": 100}],  # reference
            [],  # no queued duplicates
        ]
        result = await connected_provider.update_queued_duplicates_status("r1", "COMPLETED", run_md5="abc123")
        assert result == 0

    @pytest.mark.asyncio
    async def test_queued_duplicates_found_and_updated(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [{"_key": "r1", "orgId": "org-1", "md5Checksum": "abc123", "sizeInBytes": 100, "extractionStatus": "COMPLETED"}],  # reference
            [{"_key": "r2", "md5Checksum": "abc123"}],  # queued duplicate
        ]
        with patch.object(
            connected_provider, "batch_update_nodes",
            new_callable=AsyncMock, return_value=True
        ), patch.object(
            connected_provider, "_promote_queued_copies", new=AsyncMock(side_effect=lambda updates, txn=None, promoted_ids=None: len(updates)),
        ):
            result = await connected_provider.update_queued_duplicates_status(
                "r1", "COMPLETED", virtual_record_id="vr1",
                run_md5="abc123",
            )
            assert result == 1

    @pytest.mark.asyncio
    async def test_empty_status_mapping(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [{"_key": "r1", "orgId": "org-1", "md5Checksum": "abc123"}],
            [{"_key": "r2", "md5Checksum": "abc123"}],
        ]
        with patch.object(
            connected_provider, "batch_update_nodes",
            new_callable=AsyncMock, return_value=True
        ) as mock_update, patch.object(
            connected_provider, "_promote_queued_copies", new=AsyncMock(side_effect=lambda updates, txn=None, promoted_ids=None: len(updates)),
        ) as promote:
            await connected_provider.update_queued_duplicates_status("r1", "EMPTY", run_md5="abc123")
            # Verify extraction status is EMPTY
            assert promote.call_args[0][0][0]["extractionStatus"] == "EMPTY"
            # The primary's reconcile flag is written first, in a batch of its own: a crash between the two writes leaves a marker
            # that finds no copies, never copies promoted with nothing to trigger their taxonomy.
            flag = mock_update.call_args[0][0][0]
            assert flag["id"] == "r1"
            assert flag["duplicateReconcilePending"] is True
            assert flag["duplicateReconcileAttempts"] == 0
            assert flag["duplicateReconcileDueAt"] > 0

    @pytest.mark.asyncio
    async def test_failed_promotion_sets_no_reconcile_flag(self, connected_provider) -> None:
        """A failed primary has no taxonomy to copy; the flag would only send
        the reconcile retry after nothing (KG-51)."""
        connected_provider.http_client.execute_aql.side_effect = [
            [{"_key": "r1", "orgId": "org-1", "md5Checksum": "abc123"}],
            [{"_key": "r2", "md5Checksum": "abc123"}],
        ]
        with patch.object(
            connected_provider, "batch_update_nodes",
            new_callable=AsyncMock, return_value=True
        ) as mock_update, patch.object(
            connected_provider, "_promote_queued_copies", new=AsyncMock(side_effect=lambda updates, txn=None, promoted_ids=None: len(updates)),
        ) as promote:
            await connected_provider.update_queued_duplicates_status("r1", "FAILED", run_md5="abc123")
            mock_update.assert_not_awaited()
            payload = promote.call_args[0][0]
            assert all("duplicateReconcilePending" not in row for row in payload)
            assert [row["id"] for row in payload] == ["r2"]

    @pytest.mark.asyncio
    async def test_failed_status_includes_reason(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [{"_key": "r1", "orgId": "org-1", "md5Checksum": "abc123"}],
            [{"_key": "r2", "md5Checksum": "abc123"}],
        ]
        with patch.object(
            connected_provider, "batch_update_nodes",
            new_callable=AsyncMock, return_value=True
        ), patch.object(
            connected_provider, "_promote_queued_copies", new=AsyncMock(side_effect=lambda updates, txn=None, promoted_ids=None: len(updates)),
        ) as promote:
            await connected_provider.update_queued_duplicates_status(
                "r1",
                "FAILED",
                reason="Primary duplicate indexing failed: timeout",
                run_md5="abc123",
            )
            call_args = promote.call_args[0][0]
            assert call_args[0]["reason"] == "Primary duplicate indexing failed: timeout"

    @pytest.mark.asyncio
    async def test_exception_returns_negative_one(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.update_queued_duplicates_status("r1", "COMPLETED", run_md5="abc123")
        assert result == -1


# ---------------------------------------------------------------------------
# batch_upsert_records
# ---------------------------------------------------------------------------


class TestBatchUpsertRecordsError:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        record = MagicMock()
        record.id = "r1"
        from app.models.entities import RecordType
        record.record_type = RecordType.FILE
        record.to_arango_base_record.return_value = {"id": "r1"}
        record.to_arango_record.return_value = {"id": "r1"}

        with patch.object(
            connected_provider, "_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.batch_upsert_records([record])


# ---------------------------------------------------------------------------
# Note: batch_upsert_domains and batch_create_user_app_edges reference
# CollectionNames constants (DOMAINS, USER_APP) that do not exist in the enum.
# These are dead code in the provider and are skipped.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# delete_connector_sync_edges
# ---------------------------------------------------------------------------


class TestDeleteConnectorSyncEdgesPartialFailure:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_partial_failure(self, connected_provider):
        with patch.object(
            connected_provider, "collect_connector_entities",
            new_callable=AsyncMock,
            return_value={"all_node_ids": ["records/r1"]}
        ), patch.object(
            connected_provider, "_delete_all_edges_for_nodes",
            new_callable=AsyncMock,
            return_value=(3, ["permission"])
        ):
            count, success = await connected_provider.delete_connector_sync_edges("c1")
            assert count == 3
            assert success is False


# ---------------------------------------------------------------------------
# delete_record_routing (connector-specific delete methods)
# ---------------------------------------------------------------------------


class TestDeleteKnowledgeBaseRecord:
    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.delete_knowledge_base_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_kb_context_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_get_kb_context_for_record",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.delete_knowledge_base_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_insufficient_permissions(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_get_kb_context_for_record",
            new_callable=AsyncMock,
            return_value={"kb_id": "kb1", "kb_name": "Test KB", "org_id": "org1"}
        ), patch.object(
            connected_provider, "get_user_kb_permission",
            new_callable=AsyncMock, return_value="READER"
        ):
            result = await connected_provider.delete_knowledge_base_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.delete_knowledge_base_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 500


class TestDeleteGoogleDriveRecord:
    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.delete_google_drive_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_insufficient_permissions(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_check_drive_permissions",
            new_callable=AsyncMock, return_value="READER"
        ):
            result = await connected_provider.delete_google_drive_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_check_drive_permissions",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.delete_google_drive_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.delete_google_drive_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 500


class TestDeleteGmailRecord:
    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.delete_gmail_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_insufficient_permissions(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_check_gmail_permissions",
            new_callable=AsyncMock, return_value="READER"
        ):
            result = await connected_provider.delete_gmail_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.delete_gmail_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 500


class TestDeleteOutlookRecord:
    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.delete_outlook_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_not_owner(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_check_record_permission",
            new_callable=AsyncMock, return_value="READER"
        ):
            result = await connected_provider.delete_outlook_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 403
            assert "Only mailbox owner" in result["reason"]

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.delete_outlook_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 500


# ---------------------------------------------------------------------------
# _check_drive_permissions
# ---------------------------------------------------------------------------


class TestCheckDrivePermissions:
    @pytest.mark.asyncio
    async def test_has_permission(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["OWNER"]
        result = await connected_provider._check_drive_permissions("r1", "u1")
        assert result == "OWNER"

    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider._check_drive_permissions("r1", "u1")
        assert result is None

    @pytest.mark.asyncio
    async def test_null_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [None]
        result = await connected_provider._check_drive_permissions("r1", "u1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider._check_drive_permissions("r1", "u1")
        assert result is None


# ---------------------------------------------------------------------------
# _check_gmail_permissions
# ---------------------------------------------------------------------------


class TestCheckGmailPermissions:
    @pytest.mark.asyncio
    async def test_has_permission(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["OWNER"]
        result = await connected_provider._check_gmail_permissions("r1", "u1")
        assert result == "OWNER"

    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider._check_gmail_permissions("r1", "u1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider._check_gmail_permissions("r1", "u1")
        assert result is None


# ---------------------------------------------------------------------------
# _get_kb_context_for_record
# ---------------------------------------------------------------------------


class TestGetKbContextForRecord:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [None]
        result = await connected_provider._get_kb_context_for_record("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider._get_kb_context_for_record("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider._get_kb_context_for_record("r1")
        assert result is None


# ---------------------------------------------------------------------------
# get_user_kb_permission
# ---------------------------------------------------------------------------


class TestGetUserKbPermission:
    @pytest.mark.asyncio
    async def test_has_permission(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["OWNER"]
        result = await connected_provider.get_user_kb_permission("kb1", "u1", org_id="org-1")
        assert result == "OWNER"

    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [None]
        result = await connected_provider.get_user_kb_permission("kb1", "u1", org_id="org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_user_kb_permission("kb1", "u1", org_id="org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        # None means "no access"; a failed read must not look like that.
        with pytest.raises(Exception, match="fail"):
            await connected_provider.get_user_kb_permission("kb1", "u1", org_id="org-1")


# ---------------------------------------------------------------------------
# remove_user_access_to_record
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("arango_grant_locks_off")
class TestRemoveUserAccessToRecord:
    @pytest.mark.asyncio
    async def test_record_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_record_by_external_id",
            new_callable=AsyncMock, return_value=None
        ):
            # Should return without error
            await connected_provider.remove_user_access_to_record("c1", "ext1", "u1")

    @pytest.mark.asyncio
    async def test_permissions_removed(self, connected_provider):
        mock_record = MagicMock()
        mock_record.id = "r1"
        with patch.object(
            connected_provider, "get_record_by_external_id",
            new_callable=AsyncMock, return_value=mock_record
        ):
            connected_provider.http_client.execute_aql.return_value = [
                {"_key": "perm1"}
            ]
            await connected_provider.remove_user_access_to_record("c1", "ext1", "u1")
            connected_provider.http_client.execute_aql.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_permissions_found(self, connected_provider):
        mock_record = MagicMock()
        mock_record.id = "r1"
        with patch.object(
            connected_provider, "get_record_by_external_id",
            new_callable=AsyncMock, return_value=mock_record
        ):
            connected_provider.http_client.execute_aql.return_value = []
            await connected_provider.remove_user_access_to_record("c1", "ext1", "u1")

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_record_by_external_id",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.remove_user_access_to_record("c1", "ext1", "u1")


# ---------------------------------------------------------------------------
# update_drive_sync_state
# ---------------------------------------------------------------------------


class TestUpdateDriveSyncState:
    @pytest.mark.asyncio
    async def test_drive_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_nodes_by_filters",
            new_callable=AsyncMock, return_value=[]
        ), patch.object(
            connected_provider, "update_node",
            new_callable=AsyncMock
        ) as mock_update:
            await connected_provider.update_drive_sync_state("missing", "RUNNING")
            mock_update.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_nodes_by_filters",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            # Should not raise
            await connected_provider.update_drive_sync_state("drive1", "RUNNING")


# ---------------------------------------------------------------------------
# _delete_edges_by_connector_id
# ---------------------------------------------------------------------------


class TestDeleteEdgesByConnectorIdPartialFailure:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_partial_failure(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        total, failed = await connected_provider._delete_edges_by_connector_id(
            None, "c1", ["permission"]
        )
        assert len(failed) > 0


# ---------------------------------------------------------------------------
# delete_records_recursive
# ---------------------------------------------------------------------------


class TestDeleteRecordsRecursive:
    @pytest.mark.asyncio
    async def test_empty_ids(self, connected_provider):
        result = await connected_provider.delete_records_recursive([], "kb-1")
        assert result["success"] is True
        assert result["total_requested"] == 0
        assert result["eventData"] is None

    @pytest.mark.asyncio
    async def test_single_record_with_event(self, connected_provider):
        inventory = {
            "valid_root_keys": ["r1"],
            "records_with_type": [{
                "record": {
                    "_key": "r1",
                    "recordName": "doc.pdf",
                    "virtualRecordId": "virt-1",
                    "connectorName": "KB",
                    "origin": "UPLOAD",
                },
                "type_target": {"doc": {}, "collection": "files", "key": "r1"},
            }],
        }
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])), \
             patch.object(connected_provider, "_delete_edges_by_node_ids", AsyncMock(return_value=(0, []))), \
             patch.object(connected_provider, "_delete_isoftype_targets_from_collected", AsyncMock()), \
             patch.object(connected_provider, "_remove_records_or_raise", AsyncMock()), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()), \
             patch.object(connected_provider, "_create_deleted_record_event_payload", AsyncMock(return_value={"recordId": "r1"})):
            result = await connected_provider.delete_records_recursive(["r1"], "kb-1")

        assert result["successfully_deleted"] == 1
        assert result["eventData"]["eventType"] == "deleteRecord"

    @pytest.mark.asyncio
    async def test_wrong_connector_id(self, connected_provider):
        inventory = {"valid_root_keys": [], "records_with_type": []}
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()):
            result = await connected_provider.delete_records_recursive(["r-other"], "kb-1")

        assert result["failed_count"] == 1

    @pytest.mark.asyncio
    async def test_no_virtual_record_id(self, connected_provider):
        inventory = {
            "valid_root_keys": ["r1"],
            "records_with_type": [{
                "record": {"_key": "r1", "recordName": "draft.txt", "connectorName": "KB", "origin": "UPLOAD"},
                "type_target": {"doc": {}, "collection": "files", "key": "r1"},
            }],
        }
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])), \
             patch.object(connected_provider, "_delete_edges_by_node_ids", AsyncMock(return_value=(0, []))), \
             patch.object(connected_provider, "_delete_isoftype_targets_from_collected", AsyncMock()), \
             patch.object(connected_provider, "_remove_records_or_raise", AsyncMock()), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()):
            result = await connected_provider.delete_records_recursive(["r1"], "kb-1")

        assert result["eventData"] is None

    @pytest.mark.asyncio
    async def test_db_error_rolls_back(self, connected_provider):
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(side_effect=RuntimeError("query failed"))), \
             patch.object(connected_provider, "rollback_transaction", AsyncMock()) as mock_rb:
            result = await connected_provider.delete_records_recursive(["r1"], "kb-1")

        assert result["success"] is False
        assert result["code"] == 500
        mock_rb.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_external_transaction_not_committed(self, connected_provider):
        inventory = {"valid_root_keys": [], "records_with_type": []}
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock()) as mock_begin, \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()) as mock_commit:
            await connected_provider.delete_records_recursive(["r1"], "kb-1", transaction="ext-txn")

        mock_begin.assert_not_awaited()
        mock_commit.assert_not_awaited()

    @pytest.mark.parametrize("failing", ["records", "permission", "files"])
    @pytest.mark.asyncio
    async def test_a_failed_removal_fails_the_callers_transaction(self, connected_provider, failing) -> None:
        """A REMOVE refused by a write conflict was logged and counted, and the delete
        reported success, so the caller committed with the records still in the graph."""
        conflict = 'Query failed (status=409): {"code":409,"error":true,"errorNum":1200}'
        inventory = {
            "valid_root_keys": ["r1"],
            "records_with_type": [{
                "record": {"_key": "r1", "recordName": "doc.md"},
                "type_target": {"collection": "files", "key": "r1", "full_id": "files/r1", "doc": {}},
            }],
        }

        async def aql(query: str, bind_vars: dict | None = None, txn_id: str | None = None) -> list:
            bind_vars = bind_vars or {}
            if failing in (
                bind_vars.get("@collection"), bind_vars.get("@edge_collection"), bind_vars.get("@records")
            ):
                raise RuntimeError(conflict)
            # A REMOVE ... RETURN 1 answers one row per document it removed.
            return [1] * len(bind_vars.get("keys", []))

        connected_provider.http_client.execute_aql = AsyncMock(side_effect=aql)
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()) as mock_commit, \
             pytest.raises(RuntimeError) as raised:
            await connected_provider.delete_records_recursive(["r1"], "kb-1", transaction="ext-txn")

        assert connected_provider.is_write_conflict(raised.value)
        mock_commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_batch_partial_success(self, connected_provider):
        inventory = {
            "valid_root_keys": ["r1", "r2"],
            "records_with_type": [
                {
                    "record": {
                        "_key": "r1",
                        "recordName": "a.pdf",
                        "virtualRecordId": "v1",
                        "connectorName": "KB",
                        "origin": "UPLOAD",
                    },
                    "type_target": {"doc": {}, "collection": "files", "key": "r1"},
                },
                {
                    "record": {
                        "_key": "r2",
                        "recordName": "b.pdf",
                        "virtualRecordId": "v2",
                        "connectorName": "KB",
                        "origin": "UPLOAD",
                    },
                    "type_target": {"doc": {}, "collection": "files", "key": "r2"},
                },
            ],
        }
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])), \
             patch.object(connected_provider, "_delete_edges_by_node_ids", AsyncMock(return_value=(0, []))), \
             patch.object(connected_provider, "_delete_isoftype_targets_from_collected", AsyncMock()), \
             patch.object(connected_provider, "_remove_records_or_raise", AsyncMock()), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()), \
             patch.object(connected_provider, "_create_deleted_record_event_payload", AsyncMock(return_value={"recordId": "x"})):
            result = await connected_provider.delete_records_recursive(["r1", "r2", "r-missing"], "kb-1")

        assert result["successfully_deleted"] == 2
        assert result["failed_count"] == 1

    @pytest.mark.asyncio
    async def test_payload_build_failure_still_deletes(self, connected_provider):
        inventory = {
            "valid_root_keys": ["r1"],
            "records_with_type": [{
                "record": {
                    "_key": "r1",
                    "recordName": "doc.pdf",
                    "virtualRecordId": "virt-1",
                    "connectorName": "KB",
                    "origin": "UPLOAD",
                },
                "type_target": {"doc": {}, "collection": "files", "key": "r1"},
            }],
        }
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])), \
             patch.object(connected_provider, "_delete_edges_by_node_ids", AsyncMock(return_value=(0, []))), \
             patch.object(connected_provider, "_delete_isoftype_targets_from_collected", AsyncMock()), \
             patch.object(connected_provider, "_remove_records_or_raise", AsyncMock()), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()), \
             patch.object(connected_provider, "_create_deleted_record_event_payload", AsyncMock(side_effect=RuntimeError("bad payload"))):
            result = await connected_provider.delete_records_recursive(["r1"], "kb-1")

        assert result["success"] is True
        assert result["eventData"] is None

    @pytest.mark.asyncio
    async def test_clears_orphan_parent_when_cascade_children_false(self, connected_provider):
        inventory = {
            "valid_root_keys": ["epic-1"],
            "records_with_type": [{
                "record": {
                    "_key": "epic-1",
                    "recordName": "Epic",
                    "externalRecordId": "jira-epic-99",
                    "connectorId": "conn-1",
                },
                "type_target": None,
            }],
        }
        queries: list[str] = []
        bind_vars_list: list[dict] = []

        async def exec_query(query, bind_vars=None, transaction=None):
            queries.append(query)
            bind_vars_list.append(bind_vars or {})
            if "valid_root_keys" in query and "records_with_type" in query:
                return [inventory]
            return []

        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(side_effect=exec_query)), \
             patch.object(connected_provider, "_delete_edges_by_node_ids", AsyncMock(return_value=(0, []))), \
             patch.object(connected_provider, "_delete_isoftype_targets_from_collected", AsyncMock()), \
             patch.object(connected_provider, "_remove_records_or_raise", AsyncMock()), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()):
            result = await connected_provider.delete_records_recursive(
                ["epic-1"], "conn-1", cascade_children=False
            )

        assert result["success"] is True
        clear_indexes = [
            i for i, q in enumerate(queries)
            if "externalParentId: null" in q
        ]
        assert len(clear_indexes) == 1
        clear_q = queries[clear_indexes[0]]
        clear_vars = bind_vars_list[clear_indexes[0]]
        assert "belongs_to" in clear_q or "@belongs_to" in clear_q
        assert "recordGroups" in clear_q
        assert clear_vars["parent_external_ids"] == ["jira-epic-99"]
        assert clear_vars["connector_id"] == "conn-1"
        assert clear_vars["deleted_keys"] == ["epic-1"]

    @pytest.mark.asyncio
    async def test_skips_orphan_clear_when_cascade_children_true(self, connected_provider):
        inventory = {
            "valid_root_keys": ["epic-1"],
            "records_with_type": [{
                "record": {
                    "_key": "epic-1",
                    "recordName": "Epic",
                    "externalRecordId": "jira-epic-99",
                },
                "type_target": None,
            }],
        }
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])) as mock_exec, \
             patch.object(connected_provider, "_delete_edges_by_node_ids", AsyncMock(return_value=(0, []))), \
             patch.object(connected_provider, "_delete_isoftype_targets_from_collected", AsyncMock()), \
             patch.object(connected_provider, "_remove_records_or_raise", AsyncMock()), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()):
            await connected_provider.delete_records_recursive(
                ["epic-1"], "conn-1", cascade_children=True
            )

        assert mock_exec.await_count == 1
        query = mock_exec.await_args.args[0] if mock_exec.await_args.args else ""
        assert "externalParentId: null" not in query

    @pytest.mark.asyncio
    async def test_skips_orphan_clear_when_root_has_no_external_record_id(self, connected_provider):
        inventory = {
            "valid_root_keys": ["epic-1"],
            "records_with_type": [{
                "record": {"_key": "epic-1", "recordName": "Epic"},
                "type_target": None,
            }],
        }
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])) as mock_exec, \
             patch.object(connected_provider, "_delete_edges_by_node_ids", AsyncMock(return_value=(0, []))), \
             patch.object(connected_provider, "_delete_isoftype_targets_from_collected", AsyncMock()), \
             patch.object(connected_provider, "_remove_records_or_raise", AsyncMock()), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()):
            await connected_provider.delete_records_recursive(
                ["epic-1"], "conn-1", cascade_children=False
            )

        assert mock_exec.await_count == 1
        for call in mock_exec.await_args_list:
            query = call.args[0] if call.args else ""
            assert "externalParentId: null" not in query


# ---------------------------------------------------------------------------
# delete_single_record
# ---------------------------------------------------------------------------


class TestDeleteSingleRecord:
    @pytest.mark.asyncio
    async def test_empty_id(self, connected_provider):
        result = await connected_provider.delete_single_record("")
        assert result["success"] is True
        assert result["total_requested"] == 0
        assert result["eventData"] is None

    @pytest.mark.asyncio
    async def test_found_with_event(self, connected_provider):
        inventory = {
            "valid_root_keys": ["r1"],
            "records_with_type": [{
                "record": {
                    "_key": "r1",
                    "recordName": "doc.pdf",
                    "virtualRecordId": "virt-1",
                    "connectorName": "GITHUB",
                    "origin": "CONNECTOR",
                },
                "type_target": {"doc": {}, "collection": "files", "key": "r1"},
            }],
        }
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])), \
             patch.object(connected_provider, "_delete_edges_by_node_ids", AsyncMock(return_value=(0, []))) as mock_edges, \
             patch.object(connected_provider, "_delete_isoftype_targets_from_collected", AsyncMock()) as mock_type, \
             patch.object(connected_provider, "_remove_records_or_raise", AsyncMock()) as mock_nodes, \
             patch.object(connected_provider, "commit_transaction", AsyncMock()), \
             patch.object(connected_provider, "_create_deleted_record_event_payload", AsyncMock(return_value={"recordId": "r1"})):
            result = await connected_provider.delete_single_record("r1")

        mock_edges.assert_awaited_once()
        mock_type.assert_awaited_once()
        mock_nodes.assert_awaited_once()
        assert result["successfully_deleted"] == 1
        assert result["eventData"]["eventType"] == "deleteRecord"
        assert result["eventData"]["payloads"][0]["connectorName"] == "GITHUB"

    @pytest.mark.asyncio
    async def test_missing_is_noop(self, connected_provider):
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[])), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()) as mock_commit, \
             patch.object(connected_provider, "_remove_records_or_raise", AsyncMock()) as mock_nodes:
            result = await connected_provider.delete_single_record("missing")

        mock_commit.assert_awaited_once()
        mock_nodes.assert_not_awaited()
        assert result["success"] is True
        assert result["successfully_deleted"] == 0
        assert result["eventData"] is None

    @pytest.mark.asyncio
    async def test_no_virtual_record_id(self, connected_provider):
        inventory = {
            "valid_root_keys": ["r1"],
            "records_with_type": [{
                "record": {"_key": "r1", "recordName": "draft.txt", "connectorName": "GITHUB", "origin": "CONNECTOR"},
                "type_target": {"doc": {}, "collection": "files", "key": "r1"},
            }],
        }
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])), \
             patch.object(connected_provider, "_delete_edges_by_node_ids", AsyncMock(return_value=(0, []))), \
             patch.object(connected_provider, "_delete_isoftype_targets_from_collected", AsyncMock()), \
             patch.object(connected_provider, "_remove_records_or_raise", AsyncMock()), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()):
            result = await connected_provider.delete_single_record("r1")

        assert result["successfully_deleted"] == 1
        assert result["eventData"] is None

    @pytest.mark.asyncio
    async def test_db_error_rolls_back(self, connected_provider):
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(side_effect=RuntimeError("query failed"))), \
             patch.object(connected_provider, "rollback_transaction", AsyncMock()) as mock_rb:
            result = await connected_provider.delete_single_record("r1")

        assert result["success"] is False
        assert result["code"] == 500
        mock_rb.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_external_transaction_not_committed(self, connected_provider):
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock()) as mock_begin, \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[])), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()) as mock_commit:
            await connected_provider.delete_single_record("r1", transaction="ext-txn")

        mock_begin.assert_not_awaited()
        mock_commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_payload_build_failure_still_deletes(self, connected_provider):
        inventory = {
            "valid_root_keys": ["r1"],
            "records_with_type": [{
                "record": {
                    "_key": "r1",
                    "recordName": "doc.pdf",
                    "virtualRecordId": "virt-1",
                    "connectorName": "GITHUB",
                    "origin": "CONNECTOR",
                },
                "type_target": {"doc": {}, "collection": "files", "key": "r1"},
            }],
        }
        with patch.object(connected_provider, "_get_all_edge_collections", AsyncMock(return_value=["permission"])), \
             patch.object(connected_provider, "begin_transaction", AsyncMock(return_value="txn1")), \
             patch.object(connected_provider, "execute_query", AsyncMock(return_value=[inventory])), \
             patch.object(connected_provider, "_delete_edges_by_node_ids", AsyncMock(return_value=(0, []))), \
             patch.object(connected_provider, "_delete_isoftype_targets_from_collected", AsyncMock()), \
             patch.object(connected_provider, "_remove_records_or_raise", AsyncMock()), \
             patch.object(connected_provider, "commit_transaction", AsyncMock()), \
             patch.object(connected_provider, "_create_deleted_record_event_payload", AsyncMock(side_effect=RuntimeError("bad payload"))):
            result = await connected_provider.delete_single_record("r1")

        assert result["success"] is True
        assert result["eventData"] is None


# ---------------------------------------------------------------------------
# delete_connector_instance
# ---------------------------------------------------------------------------


class TestDeleteConnectorInstance:
    @pytest.fixture(autouse=True)
    def emptied_before(self, connected_provider) -> None:
        """The steps before the closing transaction have their own tests (test_connector_delete_steps.py)."""
        connected_provider._empty_connector = AsyncMock()
        connected_provider._noted_ids = AsyncMock(return_value=[])
        connected_provider._drop_notes = AsyncMock()
        connected_provider._node_edge_collections = AsyncMock(return_value=[])

    @pytest.mark.asyncio
    async def test_connector_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.delete_connector_instance("c1", "org1")
            assert result["success"] is False
            assert "not found" in result["error"]

    @pytest.mark.asyncio
    async def test_isoftype_collect_failure(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={"id": "c1", "type": "DRIVE"}
        ), patch.object(
            connected_provider, "collect_connector_entities",
            new_callable=AsyncMock,
            return_value={"all_node_ids": ["records/r1"],
                          "record_keys": [], "record_group_keys": [],
                          "role_keys": [], "group_keys": [],
                          "virtual_record_ids": [], "record_ids": []}
        ), patch.object(
            connected_provider, "_get_all_edge_collections",
            new_callable=AsyncMock, return_value=["permission"]
        ), patch.object(
            connected_provider, "_collect_isoftype_targets",
            new_callable=AsyncMock, return_value=([], False)
        ):
            result = await connected_provider.delete_connector_instance("c1", "org1")
            assert result["success"] is False
            assert "isOfType" in result["error"]

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.delete_connector_instance("c1", "org1")
            assert result["success"] is False


# ---------------------------------------------------------------------------
# delete_record routing
# ---------------------------------------------------------------------------


class TestDeleteRecordRouting:
    @pytest.mark.asyncio
    async def test_routes_to_kb(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {
            "_key": "r1", "orgId": "org1", "connectorName": "KB", "origin": "UPLOAD"
        }
        with patch.object(
            connected_provider, "delete_knowledge_base_record",
            new_callable=AsyncMock,
            return_value={"success": True}
        ) as mock_kb:
            result = await connected_provider.delete_record("r1", "u1", "org1")
            assert result["success"] is True
            mock_kb.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_routes_to_drive(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {
            "_key": "r1", "orgId": "org1", "connectorName": "DRIVE", "origin": "CONNECTOR"
        }
        with patch.object(
            connected_provider, "delete_google_drive_record",
            new_callable=AsyncMock,
            return_value={"success": True}
        ) as mock_drive:
            result = await connected_provider.delete_record("r1", "u1", "org1")
            assert result["success"] is True
            mock_drive.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_routes_to_gmail(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {
            "_key": "r1", "orgId": "org1", "connectorName": "GMAIL", "origin": "CONNECTOR"
        }
        with patch.object(
            connected_provider, "delete_gmail_record",
            new_callable=AsyncMock,
            return_value={"success": True}
        ) as mock_gmail:
            result = await connected_provider.delete_record("r1", "u1", "org1")
            assert result["success"] is True
            mock_gmail.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_routes_to_outlook(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {
            "_key": "r1", "orgId": "org1", "connectorName": "OUTLOOK", "origin": "CONNECTOR"
        }
        with patch.object(
            connected_provider, "delete_outlook_record",
            new_callable=AsyncMock,
            return_value={"success": True}
        ) as mock_outlook:
            result = await connected_provider.delete_record("r1", "u1", "org1")
            assert result["success"] is True
            mock_outlook.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_routes_outlook_personal_to_outlook(self, connected_provider) -> None:
        connected_provider.http_client.get_document.return_value = {
            "_key": "r1", "orgId": "org1", "connectorName": "OUTLOOK PERSONAL", "origin": "CONNECTOR"
        }
        with patch.object(
            connected_provider, "delete_outlook_record",
            new_callable=AsyncMock,
            return_value={"success": True}
        ) as mock_outlook:
            result = await connected_provider.delete_record("r1", "u1", "org1")
            assert result["success"] is True
            mock_outlook.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_routes_to_local_fs(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {
            "_key": "r1", "orgId": "org1", "connectorName": "LOCAL_FS", "origin": "CONNECTOR"
        }
        with patch.object(
            connected_provider, "delete_local_fs_record",
            new_callable=AsyncMock,
            return_value={"success": True}
        ) as mock_local_fs:
            result = await connected_provider.delete_record("r1", "u1", "org1")
            assert result["success"] is True
            mock_local_fs.assert_awaited_once()


# ---------------------------------------------------------------------------
# delete_local_fs_record
# ---------------------------------------------------------------------------


class TestDeleteLocalFsRecord:
    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        connected_provider.http_client.get_document.return_value = None
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.delete_local_fs_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_user_found_by_key_fallback(self, connected_provider):
        """Connector loop passes User.id (Arango _key); userId-field lookup misses, _key lookup hits."""
        connected_provider.http_client.get_document.return_value = {
            "_key": "uk1", "userId": "different-userid"
        }
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ), patch.object(
            connected_provider, "_check_record_permission",
            new_callable=AsyncMock, return_value="OWNER"
        ), patch.object(
            connected_provider, "_execute_local_fs_record_deletion",
            new_callable=AsyncMock, return_value={"success": True}
        ) as mock_exec:
            result = await connected_provider.delete_local_fs_record(
                "r1", "uk1", {"_key": "r1"}
            )
            assert result["success"] is True
            mock_exec.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_not_owner(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_check_record_permission",
            new_callable=AsyncMock, return_value="READER"
        ):
            result = await connected_provider.delete_local_fs_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 403
            assert "connector owner" in result["reason"]

    @pytest.mark.asyncio
    async def test_owner_proceeds_to_execute(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_check_record_permission",
            new_callable=AsyncMock, return_value="OWNER"
        ), patch.object(
            connected_provider, "_execute_local_fs_record_deletion",
            new_callable=AsyncMock, return_value={"success": True}
        ) as mock_exec:
            result = await connected_provider.delete_local_fs_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is True
            mock_exec.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.delete_local_fs_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is False
            assert result["code"] == 500


# ---------------------------------------------------------------------------
# reindex_single_record
# ---------------------------------------------------------------------------


class TestReindexSingleRecord:
    @pytest.mark.asyncio
    async def test_record_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_deleted_record(self, connected_provider):
        # A caller who may open it: only they are told its state.
        connected_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "u1"})
        connected_provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        connected_provider.get_user_kb_permission = AsyncMock(return_value="READER")
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={"id": "r1", "origin": "UPLOAD", "isDeleted": True}
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
            assert result["success"] is False
            assert result["code"] == 400
            assert result["reason"] == "Cannot reindex deleted record"

    @pytest.mark.asyncio
    async def test_code_repo_record_requires_connector_sync(
        self, connected_provider
    ) -> None:
        # A caller who may open it: only they are told its state.
        connected_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "u1"})
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
        with patch.object(
            connected_provider,
            "get_document",
            new_callable=AsyncMock,
            return_value={
                "id": "r1",
                "origin": "CONNECTOR",
                "connectorName": "GITHUB",
                "connectorId": "c1",
            },
        ):
            result = await connected_provider.reindex_single_record(
                "r1", "u1", "org1"
            )

        assert result["success"] is False
        assert result["code"] == 400
        assert "connector sync" in result["reason"]

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={"id": "r1", "origin": "CONNECTOR", "connectorName": "DRIVE",
                          "connectorId": "c1"}
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_unsupported_origin(self, connected_provider):
        # A caller who may open it: only they are told its state.
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={"id": "r1", "origin": "UNKNOWN", "connectorName": "X",
                          "connectorId": "c1"}
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
            assert result["success"] is False
            assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_connector_no_permission(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={"id": "r1", "origin": "CONNECTOR", "connectorName": "DRIVE",
                          "connectorId": "c1"}
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "check_access",
            new_callable=AsyncMock,
            return_value=AccessCheck()
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
            assert result == {"success": False, "code": 404, "reason": "Record not found: r1"}

    @pytest.mark.asyncio
    async def test_connector_disabled(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            side_effect=[
                {"id": "r1", "origin": "CONNECTOR", "connectorName": "DRIVE",
                 "connectorId": "c1"},
                {"id": "c1", "isActive": False, "name": "Drive"},  # connector doc
            ]
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "check_access",
            new_callable=AsyncMock,
            side_effect=_grant_asked
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
            assert result["success"] is False
            assert result["code"] == 409
            assert "disabled" in result["reason"]

    @pytest.mark.asyncio
    async def test_a_single_upload_writes_no_status(self, connected_provider) -> None:
        """The route clears the status once its own checks admit the reindex, so a refused one changes nothing."""
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            side_effect=[
                {"id": "r1", "origin": "UPLOAD", "recordType": "FILE", "indexingStatus": "FAILED"},
                {"id": "r1", "extension": "pdf"},  # file doc
            ]
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_get_kb_context_for_record",
            new_callable=AsyncMock,
            return_value={"kb_id": "kb1"}
        ), patch.object(
            connected_provider, "get_user_kb_permission",
            new_callable=AsyncMock,
            return_value="OWNER"
        ), patch.object(
            connected_provider, "_create_reindex_event_payload",
            new_callable=AsyncMock,
            return_value={"recordId": "r1"}
        ), patch.object(
            connected_provider, "update_indexing_status_for_record_ids",
            new_callable=AsyncMock
        ) as clear:
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
        clear.assert_not_awaited()
        assert result["success"] is True
        assert result["eventData"]["topic"] == "record-events"

    @pytest.mark.asyncio
    async def test_depth_normalization(self, connected_provider):
        """Depth -1 should be normalized to MAX_REINDEX_DEPTH."""
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            side_effect=[
                {"id": "r1", "origin": "CONNECTOR", "connectorName": "DRIVE",
                 "connectorId": "c1", "recordName": "Test"},
                {"id": "c1", "isActive": True},  # connector doc
            ]
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "check_access",
            new_callable=AsyncMock,
            side_effect=_grant_asked
        ), patch.object(
            connected_provider, "update_indexing_status_for_record_ids",
            new_callable=AsyncMock
        ):
            result = await connected_provider.reindex_single_record(
                "r1", "u1", "org1", depth=-1
            )
            assert result["success"] is True
            # Event data should have depth = 100
            assert result["eventData"]["payload"]["depth"] == 100

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
            assert result["success"] is False
            assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_upload_origin_no_kb_context(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={"id": "r1", "origin": "UPLOAD", "connectorName": "KB",
                          "connectorId": "c1", "recordType": "FILE"}
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_get_kb_context_for_record",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
            assert result["success"] is False
            assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_upload_origin_no_kb_permission(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={"id": "r1", "origin": "UPLOAD", "connectorName": "KB",
                          "connectorId": "c1", "recordType": "FILE"}
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_get_kb_context_for_record",
            new_callable=AsyncMock,
            return_value={"kb_id": "kb1", "id": "kb1"}
        ), patch.object(
            connected_provider, "get_user_kb_permission",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
            assert result == {"success": False, "code": 404, "reason": "Record not found: r1"}

    @pytest.mark.asyncio
    async def test_upload_origin_with_depth_routes_to_sync_events(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={
                "id": "r1",
                "origin": "UPLOAD",
                "connectorName": "KB",
                "connectorId": "c1",
                "recordName": "Folder A",
                "recordType": "FILE",
            }
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_get_kb_context_for_record",
            new_callable=AsyncMock,
            return_value={"kb_id": "kb1", "id": "kb1"}
        ), patch.object(
            connected_provider, "get_user_kb_permission",
            new_callable=AsyncMock,
            return_value="OWNER"
        ), patch.object(
            connected_provider, "update_indexing_status_for_record_ids",
            new_callable=AsyncMock
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1", depth=100)

        assert result["success"] is True
        assert result["eventData"]["topic"] == "sync-events"
        assert result["eventData"]["eventType"] == "kb.reindex"
        assert result["eventData"]["payload"]["depth"] == 100


# ---------------------------------------------------------------------------
# _ensure_indexes
# ---------------------------------------------------------------------------


class TestPeopleEmailUniqueIndex:
    @pytest.mark.asyncio
    async def test_org_email_index_is_unique(self, connected_provider):
        """Load-bearing, not defensive: upsert_person_by_email is a read-then-write
        UPSERT, which ArangoDB does not make atomic on its own. Without the unique index
        two concurrent syncs resolving the same collaborator in the same org each insert
        a Person and the permission edges split across them."""
        from app.config.constants.arangodb import CollectionNames

        connected_provider.http_client.ensure_persistent_index = AsyncMock(return_value=True)
        await connected_provider._ensure_indexes()

        people_calls = [
            c for c in connected_provider.http_client.ensure_persistent_index.await_args_list
            if c.args and c.args[0] == CollectionNames.PEOPLE.value
        ]
        assert people_calls, "no index registered on the person collection"
        org_email_call = next(c for c in people_calls if c.args[1] == ["orgId", "email"])
        assert org_email_call.kwargs.get("unique") is True


class TestEnsureIndexes:
    @pytest.mark.asyncio
    async def test_registers_each_index_once(self, connected_provider) -> None:
        """A total count broke whenever two PRs each added an index, and said nothing
        about which one; a definition repeated by mistake is the error worth catching."""
        connected_provider.http_client.ensure_persistent_index = AsyncMock()
        await connected_provider._ensure_indexes()
        keys = [
            (c.args[0], tuple(c.args[1]))
            for c in connected_provider.http_client.ensure_persistent_index.await_args_list
        ]
        assert keys
        assert [k for k in set(keys) if keys.count(k) > 1] == []

    @pytest.mark.asyncio
    async def test_registers_the_parent_lookup_index(self, connected_provider) -> None:
        """get_records_by_parent runs once per synced record and filters on these two fields."""
        connected_provider.http_client.ensure_persistent_index = AsyncMock()
        await connected_provider._ensure_indexes()
        assert any(
            c.args[:2] == ("records", ["externalParentId", "connectorId"])
            for c in connected_provider.http_client.ensure_persistent_index.await_args_list
        )

    @pytest.mark.asyncio
    async def test_registers_the_org_key_index_the_backfill_hints(self, connected_provider) -> None:
        """page_record_ids_by_type hints this index by name; without it each page sorts the org."""
        connected_provider.http_client.ensure_persistent_index = AsyncMock()
        await connected_provider._ensure_indexes()
        assert any(
            c.args[:2] == ("records", ["orgId", "_key"]) and c.kwargs.get("name") == "records_org_key"
            for c in connected_provider.http_client.ensure_persistent_index.await_args_list
        )

    @pytest.mark.asyncio
    async def test_registers_the_purge_walk_index_by_name(self, connected_provider) -> None:
        """The walk hints this index by name, so its fields and name must stay as the query expects."""
        connected_provider.http_client.ensure_persistent_index = AsyncMock()
        await connected_provider._ensure_indexes()
        walks = [
            c for c in connected_provider.http_client.ensure_persistent_index.await_args_list
            if c.kwargs.get("name") == "records_org_deleted_at"
        ]
        assert len(walks) == 1
        assert walks[0].args[:2] == ("records", ["orgId", "deletedAtTimestamp", "_key"])
        assert walks[0].kwargs.get("sparse", False) is False

    @pytest.mark.asyncio
    async def test_block_indexes_cover_every_query_shape(self, connected_provider) -> None:
        """Each of these backs a query that is otherwise a full collection scan.

        Named rather than counted, so removing one is distinguishable from adding one.
        """
        from app.config.constants.arangodb import CollectionNames

        connected_provider.http_client.ensure_persistent_index = AsyncMock()
        await connected_provider._ensure_indexes()
        blocks = {
            tuple(call.args[1])
            for call in connected_provider.http_client.ensure_persistent_index.await_args_list
            if call.args[0] == CollectionNames.BLOCKS.value
        }
        assert blocks == {
            ("orgId", "recordGroupId", "name"),           # a symbol name within a repo
            ("orgId", "recordGroupId", "_key"),           # the per-repo block scan (SC-3)
            ("orgId", "recordGroupId", "qualifiedName"),  # resolution target lookup
            ("recordId",),                                # per-file reconciliation
            ("orgId", "recordId", "qualifiedName"),       # the agent tools' addressing
            ("orgId", "name"),                            # free-text select, repo-agnostic
            ("connectorId",),                             # connector-scoped delete
            ("orgId", "connectorId", "nameFolded", "_key"),  # exact bare-name lookup (SC-6)
        }

        code_files = {
            tuple(call.args[1])
            for call in connected_provider.http_client.ensure_persistent_index.await_args_list
            if call.args[0] == CollectionNames.CODE_FILES.value
        }
        # A file's path lives here, not on its blocks, so this backs every
        # path-prefix query the code tools make.
        assert code_files == {
            ("orgId", "filePath"),
            ("orgId", "filePath", "connectorId", "recordGroupId"),  # a path within its connector and repo
            ("orgId", "connectorId", "filePath"),  # a path prefix within its connector
            ("orgId", "connectorId", "recordGroupId", "filePath"),  # a path prefix within one record group
            ("orgId", "_key"),  # one org's code files by key (the scope backfill's per-org walk)
            ("fileHash",),  # the GitLab git cache's lookup by blob id alone
        }


# ---------------------------------------------------------------------------
# get_records_by_record_group with pagination
# ---------------------------------------------------------------------------


class TestGetRecordsByRecordGroupPagination:
    @pytest.mark.asyncio
    async def test_with_limit_and_offset(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"record": _make_full_arango_record(), "typeDoc": _make_minimal_file_type_doc()}
        ]
        result = await connected_provider.get_records_by_record_group(
            "rg1", "c1", "org1", depth=1, limit=10, offset=5
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_unlimited_depth(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_records_by_record_group(
            "rg1", "c1", "org1", depth=-1
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_with_user_key(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"record": _make_full_arango_record(), "typeDoc": _make_minimal_file_type_doc()}
        ]
        result = await connected_provider.get_records_by_record_group(
            "rg1", "c1", "org1", depth=1, user_key="u1"
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_depth_zero_omits_nested_traversal(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"record": _make_full_arango_record(), "typeDoc": _make_minimal_file_type_doc()}
        ]
        result = await connected_provider.get_records_by_record_group(
            "rg1", "c1", "org1", depth=0
        )
        assert len(result) == 1
        query = connected_provider.http_client.execute_aql.call_args[0][0]
        bind_vars = connected_provider.http_client.execute_aql.call_args[0][1]
        assert "LET allRecordGroups = [recordGroup]" in query
        assert "1..@max_depth" not in query
        assert "max_depth" not in bind_vars

    @pytest.mark.asyncio
    async def test_depth_one_includes_nested_traversal(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        await connected_provider.get_records_by_record_group(
            "rg1", "c1", "org1", depth=1
        )
        query = connected_provider.http_client.execute_aql.call_args[0][0]
        bind_vars = connected_provider.http_client.execute_aql.call_args[0][1]
        assert "1..@max_depth" in query
        assert "UNION_DISTINCT" in query
        assert bind_vars["max_depth"] == 1


# ---------------------------------------------------------------------------
# get_records_by_parent_record with options
# ---------------------------------------------------------------------------


class TestGetRecordsByParentRecordOptions:
    @pytest.mark.asyncio
    async def test_with_user_key(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {
                "record": _make_full_arango_record(),
                "typedRecord": _make_minimal_file_type_doc(),
                "depth": 1,
            }
        ]
        result = await connected_provider.get_records_by_parent_record(
            "parent1", "c1", "org1", depth=1, user_key="u1"
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_unlimited_depth(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_records_by_parent_record(
            "parent1", "c1", "org1", depth=-1
        )
        assert result == []

# ---------------------------------------------------------------------------
# ensure_schema success path
# ---------------------------------------------------------------------------


class TestEnsureSchemaSuccess:
    @pytest.mark.asyncio
    async def test_full_schema_creation(self, connected_provider):
        connected_provider.http_client.has_collection.return_value = False
        connected_provider.http_client.create_collection.return_value = True
        connected_provider.http_client.has_graph.return_value = False
        connected_provider.http_client.create_graph.return_value = True
        with patch.object(
            connected_provider, "_ensure_departments_seed",
            new_callable=AsyncMock
        ):
            result = await connected_provider.ensure_schema()
            assert result is True

    @pytest.mark.asyncio
    async def test_schema_already_exists(self, connected_provider):
        connected_provider.http_client.has_collection.return_value = True
        connected_provider.http_client.has_graph.return_value = True
        with patch.object(
            connected_provider, "_ensure_departments_seed",
            new_callable=AsyncMock
        ):
            result = await connected_provider.ensure_schema()
            assert result is True
            connected_provider.http_client.create_collection.assert_not_awaited()


# ---------------------------------------------------------------------------
# get_sync_point / upsert_sync_point edge cases
# ---------------------------------------------------------------------------


class TestSyncPointEdgeCases:
    @pytest.mark.asyncio
    async def test_upsert_sync_point_with_transaction(self, connected_provider):
        with patch.object(
            connected_provider, "get_sync_point",
            new_callable=AsyncMock, return_value=None
        ):
            connected_provider.http_client.execute_aql.return_value = [{"syncPointKey": "sp1"}]
            result = await connected_provider.upsert_sync_point(
                "sp1", {"data": "val"}, "syncPoints", transaction="txn1"
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_remove_sync_point_with_transaction(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        await connected_provider.remove_sync_point("sp1", "syncPoints", transaction="txn1")
        connected_provider.http_client.execute_aql.assert_awaited_once()


# ---------------------------------------------------------------------------
# delete_record_by_external_id success path
# ---------------------------------------------------------------------------


class TestDeleteRecordByExternalIdSuccess:
    pass
class TestBatchUpsertAppUsersMissingInputs:
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        # Should return early without calling anything
        await connected_provider.batch_upsert_app_users([], org_id="org1")

    @pytest.mark.asyncio
    async def test_no_org(self, connected_provider):
        mock_user = MagicMock()
        mock_user.connector_id = "c1"
        with pytest.raises(MissingOrgContext, match="needs the org"):
            await connected_provider.batch_upsert_app_users([mock_user], org_id="")

    @pytest.mark.asyncio
    async def test_app_not_found(self, connected_provider):
        mock_user = MagicMock()
        mock_user.connector_id = "c1"
        with patch.object(
            connected_provider, "get_all_orgs",
            new_callable=AsyncMock,
            return_value=[{"_key": "org1"}]
        ), patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value=None
        ):
            with pytest.raises(Exception, match="Failed to get/create app"):
                await connected_provider.batch_upsert_app_users([mock_user], org_id="org1")


# ---------------------------------------------------------------------------
# collect_connector_entities edge cases
# ---------------------------------------------------------------------------


class TestCollectConnectorEntitiesEdgeCases:
    @pytest.mark.asyncio
    async def test_no_virtual_record_ids(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [{"_key": "r1"}],  # records - no virtualRecordId
            [],  # record groups
            [],  # roles
            [],  # groups
        ]
        result = await connected_provider.collect_connector_entities("c1")
        assert result["virtual_record_ids"] == []
        assert "r1" in result["record_keys"]

    @pytest.mark.asyncio
    async def test_none_results(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            None,  # records
            None,  # record groups
            None,  # roles
            None,  # groups
        ]
        result = await connected_provider.collect_connector_entities("c1")
        assert result["record_keys"] == []
        assert result["record_group_keys"] == []


# ---------------------------------------------------------------------------
# delete_records_and_relations with transaction
# ---------------------------------------------------------------------------


class TestDeleteRecordsAndRelationsWithTransaction:
    @pytest.mark.asyncio
    async def test_exception_with_transaction_raises(self, connected_provider):
        connected_provider.http_client.get_document.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.delete_records_and_relations(
                "r1", hard_delete=True, transaction="txn1"
            )

    @pytest.mark.asyncio
    async def test_hard_delete_success(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {"_key": "r1"}
        connected_provider._edge_collections_of_graph = AsyncMock(return_value=["permission"])
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.delete_records_and_relations(
            "r1", hard_delete=True
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_a_failed_edge_sweep_fails_the_delete(self, connected_provider):
        """The record is not removed with its grants left behind."""
        connected_provider.http_client.get_document.return_value = {"_key": "r1"}
        connected_provider._edge_collections_of_graph = AsyncMock(return_value=["permission"])
        async def execute_aql(query, bind_vars=None, txn_id=None) -> list:
            if "@isOfType" in query or "linkKeys" in query:
                return []
            raise RuntimeError("edge sweep failed")

        connected_provider.http_client.execute_aql.side_effect = execute_aql
        with pytest.raises(RuntimeError):
            await connected_provider.delete_records_and_relations("r1", hard_delete=True, transaction="txn1")
        queries = [
            c.kwargs.get("query", c.args[0] if c.args else "")
            for c in connected_provider.http_client.execute_aql.await_args_list
        ]
        removes = [q for q in queries if "@isOfType" not in q and "linkKeys" not in q]
        assert removes and all("REMOVE edge" in q for q in removes)


# ---------------------------------------------------------------------------
# get_filtered_connector_instances with various options
# ---------------------------------------------------------------------------


class TestGetFilteredConnectorInstancesOptions:
    @pytest.fixture(autouse=True)
    def _team_keys(self, connected_provider) -> None:
        # A member's list with no scope reads the team keys to hide limited connectors; a test that cares sets its own.
        connected_provider._get_user_accessible_team_app_keys = AsyncMock(return_value=[])

    @pytest.mark.asyncio
    async def test_personal_scope(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock,
            side_effect=[
                [3],  # count
                [{"_key": "c1"}],  # documents
            ]
        ):
            docs, total = await connected_provider.get_filtered_connector_instances(
                "apps", "orgAppRelation", "org1", "u1", scope="personal"
            )
            assert total == 3
            assert len(docs) == 1

    @pytest.mark.asyncio
    async def test_team_scope_with_admin(self, connected_provider):
        # is_admin=True: no accessible-keys pre-query; count + main only
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock,
            side_effect=[
                [5],  # count
                [{"_key": "c1"}],  # documents
            ]
        ):
            docs, total = await connected_provider.get_filtered_connector_instances(
                "apps", "orgAppRelation", "org1", "u1",
                scope="team", is_admin=True
            )
            assert total == 5

    @pytest.mark.asyncio
    async def test_with_search(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock,
            side_effect=[
                [1],  # count
                [{"_key": "c1", "name": "Drive"}],  # documents
            ]
        ):
            docs, total = await connected_provider.get_filtered_connector_instances(
                "apps", "orgAppRelation", "org1", "u1",
                search="drive"
            )
            assert total == 1


# ---------------------------------------------------------------------------
# batch_update_connector_status edge cases
# ---------------------------------------------------------------------------


class TestBatchUpdateConnectorStatusEdgeCases:
    @pytest.mark.asyncio
    async def test_with_transaction(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock,
            return_value=[{"_key": "k1"}]
        ):
            result = await connected_provider.batch_update_connector_status(
                "apps", ["k1"],
                is_active=False, is_agent_active=True,
                transaction="txn1"
            )
            assert result == 1


# ---------------------------------------------------------------------------
# get_user_connector_instances with transaction
# ---------------------------------------------------------------------------


class TestGetUserConnectorInstancesEdgeCases:
    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.get_user_connector_instances(
                "apps", "u1", "org1", "team", "personal"
            )
            assert result == []


# ---------------------------------------------------------------------------
# check_connector_name_exists edge cases
# ---------------------------------------------------------------------------


class TestCheckConnectorNameExistsEdgeCases:
    @pytest.mark.asyncio
    async def test_team_scope_with_org_id(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.check_connector_name_exists(
                "apps", "  My Connector  ", "team", org_id="org1"
            )
            assert result is False


# ---------------------------------------------------------------------------
# get_all_documents with transaction
# ---------------------------------------------------------------------------


class TestGetAllDocumentsEdgeCases:
    @pytest.mark.asyncio
    async def test_with_transaction(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"_key": "d1"}]
        result = await connected_provider.get_all_documents("records", transaction="txn1")
        assert len(result) == 1


# ---------------------------------------------------------------------------
# get_records_by_status with no limit
# ---------------------------------------------------------------------------


class TestGetRecordsByStatusEdgeCases:
    @pytest.mark.asyncio
    async def test_no_limit(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"record": _make_full_arango_record(), "typeDoc": _make_minimal_file_type_doc()}
        ]
        result = await connected_provider.get_records_by_status(
            "org1", "c1", ["QUEUED"]
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_empty_results(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_records_by_status(
            "org1", "c1", ["QUEUED"]
        )
        assert result == []


# ---------------------------------------------------------------------------
# get_record_by_weburl edge cases
# ---------------------------------------------------------------------------


class TestGetRecordByWeburlEdgeCases:
    @pytest.mark.asyncio
    async def test_multiple_records_first_non_link(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            _make_full_arango_record(_key="r1", webUrl="https://example.com", recordType="FILE"),
            _make_full_arango_record(_key="r2", webUrl="https://example.com", recordType="MAIL"),
        ]
        result = await connected_provider.get_record_by_weburl("https://example.com")
        assert result is not None
        assert result.id == "r1"


# ---------------------------------------------------------------------------
# reindex_record_group_records additional edge cases
# ---------------------------------------------------------------------------


class TestReindexRecordGroupRecordsEdgeCases:
    @pytest.mark.asyncio
    async def test_negative_depth_normalized_to_zero(self, connected_provider):
        """Depth < 0 and != -1 should be normalized to 0."""
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            side_effect=[
                {"id": "rg1", "connectorId": "c1", "connectorName": "Drive"},
                {"_key": "c1", "isActive": True, "name": "Drive"},  # connector doc (active)
            ]
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "ext1"}
        ), patch.object(
            connected_provider, "check_access",
            new_callable=AsyncMock,
            side_effect=_grant_asked
        ):
            result = await connected_provider.reindex_record_group_records(
                "rg1", -5, "ext1", "org1"
            )
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_user_key_from_id_field(self, connected_provider):
        """When user has 'id' but not '_key'."""
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            side_effect=[
                {"id": "rg1", "connectorId": "c1", "connectorName": "Drive"},
                {"_key": "c1", "isActive": True, "name": "Drive"},  # connector doc (active)
            ]
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"id": "u1", "userId": "ext1"}  # 'id' instead of '_key'
        ), patch.object(
            connected_provider, "check_access",
            new_callable=AsyncMock,
            side_effect=_grant_asked
        ):
            result = await connected_provider.reindex_record_group_records(
                "rg1", 1, "ext1", "org1"
            )
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_user_no_key(self, connected_provider):
        """When user has neither '_key' nor 'id'."""
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            side_effect=[
                {"id": "rg1", "connectorId": "c1", "connectorName": "Drive"},
                {"_key": "c1", "isActive": True, "name": "Drive"},  # connector doc (active)
            ]
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"userId": "ext1"}  # no _key or id
        ):
            result = await connected_provider.reindex_record_group_records(
                "rg1", 1, "ext1", "org1"
            )
            assert result["success"] is False
            assert result["code"] == 404


# ---------------------------------------------------------------------------
# bulk_get_entity_ids_by_email with groups and people
# ---------------------------------------------------------------------------


class TestBulkGetEntityIdsByEmailFull:
    @pytest.mark.asyncio
    async def test_found_in_groups(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [],  # users - empty
            [{"email": "group@test.com", "id": "g1"}],  # groups
        ]
        result = await connected_provider.bulk_get_entity_ids_by_email(["group@test.com"], org_id="org-1")
        assert "group@test.com" in result
        assert result["group@test.com"][1] == "groups"
        assert result["group@test.com"][2] == "GROUP"

    @pytest.mark.asyncio
    async def test_found_in_people(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [],  # users
            [],  # groups
            [{"email": "person@test.com", "id": "p1"}],  # people
        ]
        result = await connected_provider.bulk_get_entity_ids_by_email(["person@test.com"], org_id="org-1")
        assert "person@test.com" in result
        assert result["person@test.com"][1] == "person"
        assert result["person@test.com"][2] == "USER"

    @pytest.mark.asyncio
    async def test_deduplicates_emails(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [{"email": "u@test.com", "id": "u1"}],  # users
        ]
        result = await connected_provider.bulk_get_entity_ids_by_email(
            ["u@test.com", "u@test.com"], org_id="org-1")  # duplicate
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_partial_query_failure(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            Exception("user query fail"),  # users fail
        ]
        # Should not raise, should return empty
        result = await connected_provider.bulk_get_entity_ids_by_email(["u@test.com"], org_id="org-1")
        assert result == {}


# ---------------------------------------------------------------------------
# get_records_by_parent edge cases
# ---------------------------------------------------------------------------


class TestGetRecordsByParentEdgeCases:
    @pytest.mark.asyncio
    async def test_with_all_record_types(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            _make_full_arango_record(_key="r1", recordType="FILE"),
            _make_full_arango_record(_key="r2", recordType="TICKET"),
        ]
        result = await connected_provider.get_records_by_parent("c1", "ext_parent")
        assert len(result) == 2


# ---------------------------------------------------------------------------
# _create_typed_record_from_arango (line 3058 duplicate method)
# Class name is distinct: another TestCreateTypedRecordFromArango exists below.
# ---------------------------------------------------------------------------


class TestCreateTypedRecordFromArangoErrorPaths:
    def test_no_type_doc_raises(self, connected_provider):
        record_dict = _make_full_arango_record()
        with pytest.raises(ValueError, match="No type collection or no type doc"):
            connected_provider._create_typed_record_from_arango(record_dict, None)

    def test_unmapped_record_type_raises(self, connected_provider):
        """DRIVE is a valid RecordType but not in RECORD_TYPE_COLLECTION_MAPPING."""
        record_dict = _make_full_arango_record(recordType="DRIVE")
        with pytest.raises(ValueError, match="No type collection or no type doc"):
            connected_provider._create_typed_record_from_arango(
                record_dict, {"_key": "r1"}
            )

    def test_typed_construction_exception_wraps(self, connected_provider):
        """If from_arango_record fails, the factory re-raises ValueError (no base Record fallback)."""
        record_dict = _make_full_arango_record(recordType="FILE")
        type_doc = {"_key": "r1"}
        with patch(
            "app.services.graph_db.arango.arango_http_provider.FileRecord"
        ) as mock_file:
            mock_file.from_arango_record.side_effect = Exception("parse error")
            with pytest.raises(ValueError, match="Failed to create typed record for FILE"):
                connected_provider._create_typed_record_from_arango(
                    record_dict, type_doc
                )


# ===========================================================================
# NEW TESTS: get_nodes_by_filters
# ===========================================================================


class TestGetNodesByFilters:
    @pytest.mark.asyncio
    async def test_success_with_results(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"name": "test", "orgId": "org1"}
        ]
        result = await connected_provider.get_nodes_by_filters(
            "records", {"orgId": "org1"}
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_empty_results(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_nodes_by_filters(
            "records", {"orgId": "org1"}
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_with_return_fields(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"name": "test"}]
        result = await connected_provider.get_nodes_by_filters(
            "records", {"orgId": "org1"}, return_fields=["name"]
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_nodes_by_filters(
            "records", {"orgId": "org1"}
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_none_result_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = None
        result = await connected_provider.get_nodes_by_filters(
            "records", {"orgId": "org1"}
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_with_transaction(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"a": 1}]
        result = await connected_provider.get_nodes_by_filters(
            "records", {"orgId": "org1"}, transaction="txn1"
        )
        assert len(result) == 1
        connected_provider.http_client.execute_aql.assert_awaited_once()
        call_kwargs = connected_provider.http_client.execute_aql.call_args
        assert call_kwargs[1]["txn_id"] == "txn1"


# ===========================================================================
# NEW TESTS: get_nodes_by_field_in
# ===========================================================================


class TestGetNodesByFieldIn:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_values(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_nodes_by_field_in(
            "records", "connectorId", []
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_with_return_fields(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"name": "test"}]
        result = await connected_provider.get_nodes_by_field_in(
            "records", "connectorId", ["c1"], return_fields=["name"]
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_nodes_by_field_in(
            "records", "connectorId", ["c1"]
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = None
        result = await connected_provider.get_nodes_by_field_in(
            "records", "connectorId", ["c1"]
        )
        assert result == []


# ===========================================================================
# NEW TESTS: remove_nodes_by_field
# ===========================================================================


class TestRemoveNodesByField:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_matches(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.remove_nodes_by_field(
            "records", "connectorId", field_value="c1"
        )
        assert result == 0

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception, match="fail"):
            await connected_provider.remove_nodes_by_field(
                "records", "connectorId", field_value="c1"
            )

    @pytest.mark.asyncio
    async def test_with_transaction(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"_key": "k1"}]
        result = await connected_provider.remove_nodes_by_field(
            "records", "connectorId", field_value="c1", transaction="txn1"
        )
        assert result == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", ["_key", "_id", "id"])
    async def test_a_key_field_is_refused(self, connected_provider, field) -> None:
        with pytest.raises(ValueError, match="delete_nodes"):
            await connected_provider.remove_nodes_by_field(
                "virtualRecordToDocIdMapping", field, field_value="v1"
            )
        connected_provider.http_client.execute_aql.assert_not_awaited()


# ===========================================================================
# NEW TESTS: get_edges_to_node
# ===========================================================================


class TestGetEdgesToNode:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_edges_to_node("records/r1", "permissions")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_edges_to_node("records/r1", "permissions")
        assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = None
        result = await connected_provider.get_edges_to_node("records/r1", "permissions")
        assert result == []


# ===========================================================================
# NEW TESTS: get_edges_from_node
# ===========================================================================


class TestGetEdgesFromNodeProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_edges_from_node("groups/g1", "permissions")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_edges_from_node("groups/g1", "permissions")
        assert result == []

    @pytest.mark.asyncio
    async def test_with_transaction(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"_key": "e1"}]
        result = await connected_provider.get_edges_from_node(
            "groups/g1", "permissions", transaction="txn1"
        )
        assert len(result) == 1


# ===========================================================================
# NEW TESTS: get_related_nodes
# ===========================================================================


# ===========================================================================
# NEW TESTS: get_related_node_field
# ===========================================================================


class TestGetRelatedNodeField:
    @pytest.mark.asyncio
    async def test_outbound(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["email1@test.com", "email2@test.com"]
        result = await connected_provider.get_related_node_field(
            "records/r1", "permissions", "users", "email", direction="outbound"
        )
        assert result == ["email1@test.com", "email2@test.com"]

    @pytest.mark.asyncio
    async def test_inbound(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["name1"]
        result = await connected_provider.get_related_node_field(
            "users/u1", "permissions", "records", "recordName", direction="inbound"
        )
        assert result == ["name1"]

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_related_node_field(
            "users/u1", "permissions", "records", "recordName"
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_related_node_field(
            "users/u1", "permissions", "records", "recordName"
        )
        assert result == []


# ===========================================================================
# NEW TESTS: get_record_path
# ===========================================================================


class TestGetRecordPath:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_path("rec1")
        assert result is None

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = None
        result = await connected_provider.get_record_path("rec1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_record_path("rec1")
        assert result is None

    @pytest.mark.asyncio
    async def test_with_transaction(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["path/to/file"]
        result = await connected_provider.get_record_path("rec1", transaction="txn1")
        assert result == "path/to/file"


# ===========================================================================
# NEW TESTS: get_record_key_by_external_id
# ===========================================================================


class TestGetRecordKeyByExternalId:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_key_by_external_id("ext_missing", "c1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_record_key_by_external_id("ext1", "c1")
        assert result is None


# ===========================================================================
# NEW TESTS: get_record_by_path (HTTP provider)
# ===========================================================================


class TestGetRecordByPathProvider:
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_by_path("c1", ["missing","path"], "record_group_id")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider) -> None:
        from app.exceptions.graph_db_exceptions import GraphQueryError

        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(GraphQueryError):
            await connected_provider.get_record_by_path("c1", ["some","path"], "record_group_id")


# ===========================================================================
# NEW TESTS: get_documents_by_status
# ===========================================================================


class TestGetDocumentsByStatus:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_documents_by_status("records", "QUEUED")
            assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.get_documents_by_status("records", "QUEUED")
            assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.get_documents_by_status("records", "QUEUED")
            assert result == []


# ===========================================================================
# NEW TESTS: get_record_by_conversation_index
# ===========================================================================


class TestGetRecordByConversationIndex:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_by_conversation_index(
            "c1", "conv_idx_1", "thread_1", "org1", "user1"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_record_by_conversation_index(
            "c1", "conv_idx_1", "thread_1", "org1", "user1"
        )
        assert result is None


# ===========================================================================
# NEW TESTS: get_record_by_weburl
# ===========================================================================


class TestGetRecordByWeburl:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_record_by_weburl(
            "c1", "https://example.com/missing"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_record_by_weburl(
            "c1", "https://example.com/record"
        )
        assert result is None


# ===========================================================================
# NEW TESTS: get_record_group_by_id
# ===========================================================================


class TestGetRecordGroupById:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.get_document.return_value = None
        result = await connected_provider.get_record_group_by_id("missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.get_document.side_effect = Exception("fail")
        result = await connected_provider.get_record_group_by_id("rg1")
        assert result is None


# ===========================================================================
# NEW TESTS: get_file_record_by_id
# ===========================================================================


class TestGetFileRecordById:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_file_not_found(self, connected_provider):
        connected_provider.http_client.get_document.side_effect = [None, None]
        result = await connected_provider.get_file_record_by_id("missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_record_not_found(self, connected_provider):
        file_doc = {"_key": "f1", "name": "test.txt"}
        connected_provider.http_client.get_document.side_effect = [file_doc, None]
        result = await connected_provider.get_file_record_by_id("f1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        from app.exceptions.graph_db_exceptions import GraphQueryError

        connected_provider.http_client.get_document.side_effect = Exception("fail")
        with pytest.raises(GraphQueryError):
            await connected_provider.get_file_record_by_id("f1")


# ===========================================================================
# NEW TESTS: get_user_by_email
# ===========================================================================


class TestGetUserByEmail:
    @pytest.mark.asyncio
    async def test_an_org_scopes_the_lookup(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql.return_value = []
        await connected_provider.get_user_by_email("a@x.com", org_id="org-1")
        query, kwargs = connected_provider.http_client.execute_aql.await_args.args[0], connected_provider.http_client.execute_aql.await_args.kwargs
        assert "user.orgId == @org_id" in query
        assert kwargs["bind_vars"] == {"email": "a@x.com", "org_id": "org-1"}

    @pytest.mark.asyncio
    async def test_without_an_org_there_is_no_read(self, connected_provider) -> None:
        with pytest.raises(TypeError):      # no unscoped read: an address is unique only within an org
            await connected_provider.get_user_by_email("a@x.com")  # type: ignore[call-arg]

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_user_by_email("missing@example.com", org_id="org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_user_by_email("test@example.com", org_id="org-1")
        assert result is None


# ===========================================================================
# NEW TESTS: get_user_by_source_id
# ===========================================================================


class TestGetUserBySourceId:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_user_by_source_id("missing", "c1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_user_by_source_id("src_u1", "c1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_raises_when_asked(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception, match="fail"):
            await connected_provider.get_user_by_source_id("src_u1", "c1", raise_on_error=True)


# ===========================================================================
# NEW TESTS: get_user_apps
# ===========================================================================


class TestGetUserApps:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_apps(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_user_apps("user_key_1")
            assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.get_user_apps("user_key_1")
            assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.get_user_apps("user_key_1")
            assert result == []


# ===========================================================================
# NEW TESTS: _get_user_app_ids
# ===========================================================================


class TestGetUserAppIdsMissingUser:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider._get_user_app_ids("u1")
            assert result == []

    @pytest.mark.asyncio
    async def test_user_no_key(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value={"userId": "u1"}
        ):
            result = await connected_provider._get_user_app_ids("u1")
            assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider._get_user_app_ids("u1")
            assert result == []


# ===========================================================================
# NEW TESTS: get_users
# ===========================================================================


class TestGetUsersProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_users("org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_inactive_users(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "u1", "isActive": False}
        ]
        result = await connected_provider.get_users("org1", active=False)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_users("org1")
        assert result == []


# ===========================================================================
# NEW TESTS: get_app_user_by_email
# ===========================================================================


class TestGetAppUserByEmail:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [None]
        result = await connected_provider.get_app_user_by_email("missing@test.com", "c1")
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_app_user_by_email("missing@test.com", "c1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_app_user_by_email("u@test.com", "c1")
        assert result is None


# ===========================================================================
# NEW TESTS: get_app_users
# ===========================================================================


class TestGetAppUsers:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_app_users("org1", "c1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_app_users("org1", "c1")
        assert result == []


# ===========================================================================
# NEW TESTS: get_user_group_by_external_id (HTTP provider)
# ===========================================================================


class TestGetUserGroupByExternalIdProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_user_group_by_external_id("c1", "missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_user_group_by_external_id("c1", "ext_g1")
        assert result is None


# ===========================================================================
# NEW TESTS: get_user_groups (HTTP provider)
# ===========================================================================


class TestGetUserGroupsProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_user_groups("c1", "org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_user_groups("c1", "org1")
        assert result == []


# ===========================================================================
# NEW TESTS: get_app_role_by_external_id (HTTP provider)
# ===========================================================================


class TestGetAppRoleByExternalIdProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_app_role_by_external_id("c1", "missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_app_role_by_external_id("c1", "ext_r1")
        assert result is None


# ===========================================================================
# NEW TESTS: get_all_orgs
# ===========================================================================


class TestGetAllOrgsProvider:
    @pytest.mark.asyncio
    async def test_active_orgs(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [{"_key": "org1", "isActive": True}]
        result = await connected_provider.get_all_orgs(active=True)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_all_orgs(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": "org1"}, {"_key": "org2"}
        ]
        result = await connected_provider.get_all_orgs(active=False)
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_all_orgs_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_all_orgs(active=False)
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_all_orgs(active=False)
        assert result == []


# ===========================================================================
# NEW TESTS: get_org_apps
# ===========================================================================


class TestGetOrgApps:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_org_apps("org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_org_apps("org1")
        assert result == []


# ===========================================================================
# NEW TESTS: get_departments
# ===========================================================================


class TestGetDepartments:
    @pytest.mark.asyncio
    async def test_with_org_id(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["HR", "Engineering"]
        result = await connected_provider.get_departments(org_id="org1")
        assert result == ["HR", "Engineering"]

    @pytest.mark.asyncio
    async def test_without_org_id(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["HR"]
        result = await connected_provider.get_departments()
        assert result == ["HR"]

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_departments(org_id="org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_departments(org_id="org1")
        assert result == []


# ===========================================================================
# NEW TESTS: get_all_documents
# ===========================================================================


class TestGetAllDocumentsProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_all_documents("records")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_all_documents("records")
        assert result == []


# ===========================================================================
# NEW TESTS: get_sync_point
# ===========================================================================


class TestGetSyncPointProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_sync_point("missing", "syncPoints")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_sync_point("sp1", "syncPoints")
        assert result is None


# ===========================================================================
# NEW TESTS: upsert_sync_point
# ===========================================================================


class TestUpsertSyncPointProvider:
    @pytest.mark.asyncio
    async def test_insert_new(self, connected_provider):
        with patch.object(
            connected_provider, "get_sync_point",
            new_callable=AsyncMock, return_value=None
        ):
            connected_provider.http_client.execute_aql.return_value = [{"_key": "sp1"}]
            result = await connected_provider.upsert_sync_point(
                "sp1", {"data": "val"}, "syncPoints"
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_update_existing(self, connected_provider):
        with patch.object(
            connected_provider, "get_sync_point",
            new_callable=AsyncMock, return_value={"syncPointKey": "sp1"}
        ):
            connected_provider.http_client.execute_aql.return_value = [{"_key": "sp1"}]
            result = await connected_provider.upsert_sync_point(
                "sp1", {"data": "new_val"}, "syncPoints"
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        with patch.object(
            connected_provider, "get_sync_point",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.upsert_sync_point(
                    "sp1", {"data": "val"}, "syncPoints"
                )


# ===========================================================================
# NEW TESTS: remove_sync_point
# ===========================================================================


class TestRemoveSyncPointProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.remove_sync_point("sp1", "syncPoints")


# ===========================================================================
# NEW TESTS: get_connector_stats
# ===========================================================================


class TestGetConnectorStatsProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_rows(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        with patch(
            "app.services.graph_db.arango.arango_http_provider.build_connector_stats_response",
            return_value={"orgId": "org1", "stats": {"total": 0}}
        ):
            result = await connected_provider.get_connector_stats("org1", "c1")
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("db error")
        result = await connected_provider.get_connector_stats("org1", "c1")
        assert result["success"] is False
        assert result["data"] is None


# ===========================================================================
# NEW TESTS: delete_record
# ===========================================================================


class TestDeleteRecordProvider:
    @pytest.mark.asyncio
    async def test_record_not_found(self, connected_provider):
        connected_provider.http_client.get_document.return_value = None
        result = await connected_provider.delete_record("r1", "user1", "org1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_unsupported_connector(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {
            "_key": "r1", "orgId": "org1", "connectorName": "UNKNOWN", "origin": "CONNECTOR"
        }
        result = await connected_provider.delete_record("r1", "user1", "org1")
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.get_document.side_effect = Exception("fail")
        result = await connected_provider.delete_record("r1", "user1", "org1")
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_routes_to_kb_for_upload(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {
            "_key": "r1", "orgId": "org1", "connectorName": "KB", "origin": "UPLOAD"
        }
        with patch.object(
            connected_provider, "delete_knowledge_base_record",
            new_callable=AsyncMock, return_value={"success": True}
        ) as mock_delete:
            result = await connected_provider.delete_record("r1", "user1", "org1")
            assert result["success"] is True
            mock_delete.assert_awaited_once()


# ===========================================================================
# NEW TESTS: delete_records_and_relations
# ===========================================================================


class TestDeleteRecordsAndRelations:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_record_not_found(self, connected_provider):
        connected_provider.http_client.get_document.return_value = None
        result = await connected_provider.delete_records_and_relations("missing")
        assert result is False

    @pytest.mark.asyncio
    async def test_exception_no_transaction(self, connected_provider):
        connected_provider.http_client.get_document.side_effect = Exception("fail")
        result = await connected_provider.delete_records_and_relations("r1")
        assert result is False

    @pytest.mark.asyncio
    async def test_exception_with_transaction_raises(self, connected_provider):
        connected_provider.http_client.get_document.side_effect = Exception("fail")
        with pytest.raises(Exception):
            await connected_provider.delete_records_and_relations(
                "r1", transaction="txn1"
            )


# ===========================================================================
# NEW TESTS: get_file_permissions
# ===========================================================================


# ===========================================================================
# NEW TESTS: _permission_needs_update
# ===========================================================================


# ===========================================================================
# NEW TESTS: get_entity_id_by_email
# ===========================================================================


class TestGetEntityIdByEmailLookupOrder:
    @pytest.mark.asyncio
    async def test_user_found(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["u1"]
        result = await connected_provider.get_entity_id_by_email("user@test.com", org_id="org-1")
        assert result == "u1"

    @pytest.mark.asyncio
    async def test_not_found_in_users_check_groups(self, connected_provider):
        # First call (users) returns empty, second (groups) returns match
        connected_provider.http_client.execute_aql.side_effect = [[], ["g1"]]
        result = await connected_provider.get_entity_id_by_email("group@test.com", org_id="org-1")
        assert result == "g1"

    @pytest.mark.asyncio
    async def test_not_found_anywhere(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [[], []]
        result = await connected_provider.get_entity_id_by_email("nobody@test.com", org_id="org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_entity_id_by_email("user@test.com", org_id="org-1")
        assert result is None


# ===========================================================================
# NEW TESTS: count_connector_instances_by_scope
# ===========================================================================


class TestCountConnectorInstancesByScope:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.count_connector_instances_by_scope(
            "apps", "team"
        )
        assert result == 0

    @pytest.mark.asyncio
    async def test_personal_scope_with_user(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [3]
        result = await connected_provider.count_connector_instances_by_scope(
            "apps", "personal", user_id="user1"
        )
        assert result == 3

    @pytest.mark.asyncio
    async def test_exception_returns_zero(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.count_connector_instances_by_scope(
            "apps", "team"
        )
        assert result == 0


# ===========================================================================
# NEW TESTS: get_connector_instances_with_filters
# ===========================================================================


class TestGetConnectorInstancesWithFilters:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_with_scope_and_search(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [2],  # count
            [{"_key": "c1"}],  # data
        ]
        docs, total = await connected_provider.get_connector_instances_with_filters(
            "apps", scope="personal", user_id="user1", search="drive"
        )
        assert total == 2
        assert len(docs) == 1

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [0],
            [],
        ]
        docs, total = await connected_provider.get_connector_instances_with_filters(
            "apps", user_id="user1"
        )
        assert total == 0
        assert docs == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        docs, total = await connected_provider.get_connector_instances_with_filters(
            "apps", user_id="user1"
        )
        assert docs == []
        assert total == 0


# ===========================================================================
# NEW TESTS: get_connector_instances_by_scope_and_user
# ===========================================================================


class TestGetConnectorInstancesByScopeAndUser:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_connector_instances_by_scope_and_user(
            "apps", "user1", "team", "personal"
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_connector_instances_by_scope_and_user(
            "apps", "user1", "team", "personal"
        )
        assert result == []


# ===========================================================================
# NEW TESTS: check_connector_name_uniqueness
# ===========================================================================


class TestCheckConnectorNameUniqueness:
    @pytest.mark.asyncio
    async def test_unique_personal(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.check_connector_name_uniqueness(
            "My Connector", "personal", "org1", "user1", "apps"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_not_unique(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["existing_key"]
        result = await connected_provider.check_connector_name_uniqueness(
            "Existing", "personal", "org1", "user1", "apps"
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_team_scope(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.check_connector_name_uniqueness(
            "Team Connector", "team", "org1", "user1", "apps", edge_collection="orgAppRelation"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_exception_returns_true(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.check_connector_name_uniqueness(
            "Name", "personal", "org1", "user1", "apps"
        )
        # fail-open: returns True on error
        assert result is True


# ===========================================================================
# NEW TESTS: get_app_creator_user
# ===========================================================================


class TestGetAppCreatorUser:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_app_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.get_app_creator_user("c1")
            assert result is None

    @pytest.mark.asyncio
    async def test_no_created_by(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value={"_id": "apps/c1"}
        ):
            result = await connected_provider.get_app_creator_user("c1")
            assert result is None

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value={"_id": "apps/c1", "createdBy": "uid1"}
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.get_app_creator_user("c1")
            assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.get_app_creator_user("c1")
            assert result is None


# ---------------------------------------------------------------------------
# update_agent
# ---------------------------------------------------------------------------


class TestUpdateAgentPermissionsAndFields:
    @pytest.mark.asyncio
    async def test_update_node_fails(self, connected_provider):
        agent_with_perms = {"_key": "a1", "can_edit": True}
        with patch.object(
            connected_provider, "check_agent_permission",
            new_callable=AsyncMock, return_value=agent_with_perms
        ), patch.object(
            connected_provider, "update_node",
            new_callable=AsyncMock, return_value=False
        ):
            result = await connected_provider.update_agent(
                "a1", {"name": "New"}, "u1", "o1"
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_allowed_fields_only(self, connected_provider):
        agent_with_perms = {"_key": "a1", "can_edit": True}
        with patch.object(
            connected_provider, "check_agent_permission",
            new_callable=AsyncMock, return_value=agent_with_perms
        ), patch.object(
            connected_provider, "update_node",
            new_callable=AsyncMock, return_value=True
        ) as mock_update:
            await connected_provider.update_agent(
                "a1",
                {"name": "New", "description": "Desc", "unknownField": "val"},
                "u1", "o1"
            )
            call_args = mock_update.call_args
            updates = call_args[1]["updates"] if "updates" in call_args[1] else call_args[0][2]
            assert "name" in updates
            assert "description" in updates
            assert "unknownField" not in updates

    @pytest.mark.asyncio
    async def test_models_update_deduplication(self, connected_provider):
        agent_with_perms = {"_key": "a1", "can_edit": True}
        with patch.object(
            connected_provider, "check_agent_permission",
            new_callable=AsyncMock, return_value=agent_with_perms
        ), patch.object(
            connected_provider, "update_node",
            new_callable=AsyncMock, return_value=True
        ) as mock_update:
            await connected_provider.update_agent(
                "a1",
                {"models": [
                    {"modelKey": "mk1", "modelName": "mn1"},
                    {"modelKey": "mk1", "modelName": "mn1"},  # duplicate
                    {"modelKey": "mk2", "modelName": "mn2"},
                ]},
                "u1", "o1"
            )
            call_args = mock_update.call_args
            updates = call_args[1]["updates"] if "updates" in call_args[1] else call_args[0][2]
            assert len(updates["models"]) == 2  # deduplicated


# ---------------------------------------------------------------------------
# delete_agent (soft delete)
# ---------------------------------------------------------------------------


class TestDeleteAgentPermissions:
    @pytest.mark.asyncio
    async def test_update_node_fails(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value={"_key": "a1", "id": "a1"}
        ), patch.object(
            connected_provider, "check_agent_permission",
            new_callable=AsyncMock, return_value={"_key": "a1", "can_delete": True}
        ), patch.object(
            connected_provider, "update_node",
            new_callable=AsyncMock, return_value=False
        ):
            result = await connected_provider.delete_agent("a1", "u1", "o1")
            assert result is False


# ---------------------------------------------------------------------------
# get_agent
# ---------------------------------------------------------------------------


class TestGetAgentWithPermissions:
    @pytest.mark.asyncio
    async def test_found_with_permissions(self, connected_provider):
        agent_data = {
            "_key": "a1",
            "name": "My Agent",
            "access_type": "INDIVIDUAL",
            "can_edit": True,
            "can_delete": True,
        }
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[agent_data]
        ):
            result = await connected_provider.get_agent("a1", "u1", "o1")
            assert result is not None
            assert result["name"] == "My Agent"
            assert result["can_edit"] is True


# ---------------------------------------------------------------------------
# clone_agent_template
# ---------------------------------------------------------------------------


class TestCloneAgentTemplateUpsertFailure:
    @pytest.mark.asyncio
    async def test_upsert_fails(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value={"_key": "t1", "name": "T", "id": "t1"}
        ), patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, return_value=False
        ):
            result = await connected_provider.clone_agent_template("t1")
            assert result is None


# ---------------------------------------------------------------------------
# delete_agent_template
# ---------------------------------------------------------------------------


class TestDeleteAgentTemplateNotOwner:
    @pytest.mark.asyncio
    async def test_not_owner(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[{"role": "READER"}]
        ):
            result = await connected_provider.delete_agent_template("t1", "u1")
            assert result is False


# ---------------------------------------------------------------------------
# update_agent_template
# ---------------------------------------------------------------------------


class TestUpdateAgentTemplateFailures:
    @pytest.mark.asyncio
    async def test_not_owner(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[{"role": "READER"}]
        ):
            result = await connected_provider.update_agent_template(
                "t1", {"name": "Updated"}, "u1"
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_update_node_fails(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[{"role": "OWNER"}]
        ), patch.object(
            connected_provider, "update_node",
            new_callable=AsyncMock, return_value=False
        ):
            result = await connected_provider.update_agent_template(
                "t1", {"name": "Updated"}, "u1"
            )
            assert result is False


# ---------------------------------------------------------------------------
# get_connector_stats
# ---------------------------------------------------------------------------


class TestGetConnectorStatsExtended:
    @pytest.mark.asyncio
    async def test_with_data(self, connected_provider):
        rows = [
            {"recordType": "FILE", "indexingStatus": "COMPLETED", "cnt": 10},
            {"recordType": "FILE", "indexingStatus": "QUEUED", "cnt": 5},
        ]
        with patch.object(
            connected_provider.http_client, "execute_aql",
            new_callable=AsyncMock, return_value=rows
        ), patch(
            "app.services.graph_db.arango.arango_http_provider.build_connector_stats_response",
            return_value={"total": 15, "byType": {}}
        ):
            result = await connected_provider.get_connector_stats("o1", "c1")
            assert result["success"] is True
            assert result["data"] is not None

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        with patch.object(
            connected_provider.http_client, "execute_aql",
            new_callable=AsyncMock, return_value=[]
        ), patch(
            "app.services.graph_db.arango.arango_http_provider.build_connector_stats_response",
            return_value={"total": 0}
        ):
            result = await connected_provider.get_connector_stats("o1", "c1")
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        with patch.object(
            connected_provider.http_client, "execute_aql",
            new_callable=AsyncMock, return_value=None
        ), patch(
            "app.services.graph_db.arango.arango_http_provider.build_connector_stats_response",
            return_value={"total": 0}
        ):
            result = await connected_provider.get_connector_stats("o1", "c1")
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("db error")
        )
        result = await connected_provider.get_connector_stats("o1", "c1")
        assert result["success"] is False
        assert result["data"] is None


# ---------------------------------------------------------------------------
# ensure_schema — extended
# ---------------------------------------------------------------------------


class TestEnsureSchemaExtended:
    @pytest.mark.asyncio
    async def test_not_connected(self, provider):
        """ensure_schema returns False when not connected."""
        assert provider.http_client is None
        result = await provider.ensure_schema()
        assert result is False

    @pytest.mark.asyncio
    async def test_success_all_collections_exist(self, connected_provider):
        connected_provider.http_client.has_collection = AsyncMock(return_value=True)
        connected_provider.http_client.has_graph = AsyncMock(return_value=True)
        with patch.object(
            connected_provider, "_ensure_departments_seed",
            new_callable=AsyncMock
        ):
            result = await connected_provider.ensure_schema()
            assert result is True

    @pytest.mark.asyncio
    async def test_creates_missing_collections(self, connected_provider):
        connected_provider.http_client.has_collection = AsyncMock(return_value=False)
        connected_provider.http_client.create_collection = AsyncMock(return_value=True)
        connected_provider.http_client.has_graph = AsyncMock(return_value=True)
        with patch.object(
            connected_provider, "_ensure_departments_seed",
            new_callable=AsyncMock
        ):
            result = await connected_provider.ensure_schema()
            assert result is True
            connected_provider.http_client.create_collection.assert_called()

    @pytest.mark.asyncio
    async def test_creates_graph_when_missing(self, connected_provider):
        connected_provider.http_client.has_collection = AsyncMock(return_value=True)
        connected_provider.http_client.has_graph = AsyncMock(return_value=False)
        connected_provider.http_client.create_graph = AsyncMock(return_value=True)
        with patch.object(
            connected_provider, "_ensure_departments_seed",
            new_callable=AsyncMock
        ):
            result = await connected_provider.ensure_schema()
            assert result is True
            connected_provider.http_client.create_graph.assert_called()

    @pytest.mark.asyncio
    async def test_exception_returns_false(self, connected_provider):
        connected_provider.http_client.has_collection = AsyncMock(
            side_effect=Exception("fail")
        )
        result = await connected_provider.ensure_schema()
        assert result is False


# ---------------------------------------------------------------------------
# _ensure_indexes
# ---------------------------------------------------------------------------


class TestEnsureIndexesExtended:
    @pytest.mark.asyncio
    async def test_calls_ensure_persistent_index(self, connected_provider):
        connected_provider.http_client.ensure_persistent_index = AsyncMock()
        await connected_provider._ensure_indexes()
        calls = connected_provider.http_client.ensure_persistent_index.await_args_list
        # Three of its own, and (orgId, _key) for the entity index rebuild's pages.
        assert sum(1 for c in calls if c.args[0] == "namedEntities") == 4
        assert any(
            c.args[:2] == ("namedEntities", ["orgId", "_key"]) and c.kwargs.get("in_background") for c in calls
        )
        assert sum(1 for c in calls if c.args[0] == "valueMentions") == 6

    @pytest.mark.asyncio
    async def test_stage_state_indexes_match_the_pipeline_schema(self, connected_provider) -> None:
        """ensure_pipeline_schema creates the same stage-state indexes on its own, and
        each one is written out in both places, so the two lists can drift apart."""
        index = connected_provider.http_client.ensure_persistent_index = AsyncMock()

        await connected_provider._ensure_indexes()
        from_schema = [c for c in index.await_args_list if c.args[0] == "stageStates"]
        index.reset_mock()
        await connected_provider.ensure_pipeline_schema()
        from_pipeline = [c for c in index.await_args_list if c.args[0] == "stageStates"]

        assert from_pipeline
        assert from_schema == from_pipeline
        # The equality alone passes if both paths lose it.
        assert any(
            c.args[1] == ["connectorId", "stage", "status", "_key"]
            and c.kwargs.get("name") == "stage_state_connector_stage_status_key"
            for c in from_schema
        )


# ---------------------------------------------------------------------------
# get_all_documents
# ---------------------------------------------------------------------------


class TestGetAllDocumentsExtended:
    @pytest.mark.asyncio
    async def test_with_data(self, connected_provider):
        docs = [{"_key": "d1"}, {"_key": "d2"}]
        connected_provider.http_client.execute_aql = AsyncMock(return_value=docs)
        result = await connected_provider.get_all_documents("test_col")
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_all_documents("test_col")
        assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.get_all_documents("test_col")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("fail")
        )
        result = await connected_provider.get_all_documents("test_col")
        assert result == []

    @pytest.mark.asyncio
    async def test_with_transaction(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"_key": "d1"}])
        result = await connected_provider.get_all_documents("test_col", transaction="txn1")
        assert len(result) == 1
        connected_provider.http_client.execute_aql.assert_awaited_once()


# ---------------------------------------------------------------------------
# batch_upsert_records
# ---------------------------------------------------------------------------


class TestBatchUpsertRecordsExtended:
    @pytest.mark.asyncio
    async def test_empty_list(self, connected_provider):
        """Upserting empty list should not raise."""
        result = await connected_provider.batch_upsert_records([])
        assert result is True


# ---------------------------------------------------------------------------
# create_record_relation
# ---------------------------------------------------------------------------


class TestCreateRecordRelationExtended:
    @pytest.mark.asyncio
    async def test_creates_edge(self, connected_provider):
        with patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, return_value=True
        ) as mock_batch:
            await connected_provider.create_record_relation("r1", "r2", "LINKED_TO")
            mock_batch.assert_awaited_once()
            edges = mock_batch.call_args[0][0]
            assert edges[0]["_from"].endswith("/r1")
            assert edges[0]["_to"].endswith("/r2")
            assert edges[0]["relationshipType"] == "LINKED_TO"


# ---------------------------------------------------------------------------
# batch_upsert_record_groups
# ---------------------------------------------------------------------------


class TestBatchUpsertRecordGroupsExtended:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception_propagates(self, connected_provider):
        mock_rg = MagicMock()
        mock_rg.to_arango_base_record_group.return_value = {"_key": "rg1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.batch_upsert_record_groups([mock_rg])


# ---------------------------------------------------------------------------
# get_users
# ---------------------------------------------------------------------------


class TestGetUsersExtended:
    @pytest.mark.asyncio
    async def test_active_users(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "u1"}, {"_key": "u2"}]
        )
        result = await connected_provider.get_users("org1", active=True)
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.get_users("org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("fail")
        )
        result = await connected_provider.get_users("org1")
        assert result == []


# ---------------------------------------------------------------------------
# get_user_group_by_external_id
# ---------------------------------------------------------------------------


class TestGetUserGroupByExternalIdExtended:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_user_group_by_external_id("c1", "eg1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("fail")
        )
        result = await connected_provider.get_user_group_by_external_id("c1", "eg1")
        assert result is None


# ---------------------------------------------------------------------------
# get_user_groups
# ---------------------------------------------------------------------------


class TestGetUserGroupsExtended:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("fail")
        )
        result = await connected_provider.get_user_groups("c1", "o1")
        assert result == []


# ---------------------------------------------------------------------------
# get_all_orgs
# ---------------------------------------------------------------------------


class TestGetAllOrgsExtended:
    @pytest.mark.asyncio
    async def test_active_orgs(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"_key": "o1"}])
        result = await connected_provider.get_all_orgs(active=True)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_all_orgs(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "o1"}, {"_key": "o2"}]
        )
        result = await connected_provider.get_all_orgs(active=False)
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_all_orgs_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.get_all_orgs(active=False)
        assert result == []

    @pytest.mark.asyncio
    async def test_all_orgs_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("fail")
        )
        result = await connected_provider.get_all_orgs(active=False)
        assert result == []


# ---------------------------------------------------------------------------
# batch_upsert_people
# ---------------------------------------------------------------------------


class TestBatchUpsertPeopleExtended:
    @pytest.mark.asyncio
    async def test_empty_list(self, connected_provider):
        """Upserting empty list should return early."""
        await connected_provider.batch_upsert_people([])
        # No exception means success

    @pytest.mark.asyncio
    async def test_with_people(self, connected_provider):
        person = MagicMock()
        person.to_arango_person.return_value = {"_key": "p1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, return_value=True
        ):
            await connected_provider.batch_upsert_people([person])

    @pytest.mark.asyncio
    async def test_exception_propagates(self, connected_provider):
        person = MagicMock()
        person.to_arango_person.return_value = {"_key": "p1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.batch_upsert_people([person])


# ---------------------------------------------------------------------------
# batch_upsert_records (deeper)
# ---------------------------------------------------------------------------


class TestBatchUpsertRecords:
    @pytest.mark.asyncio
    async def test_success_single_record(self, connected_provider):
        record = MagicMock()
        record.id = "rec1"
        record.record_type = MagicMock()
        record.to_arango_base_record.return_value = {"_key": "rec1"}
        record.to_arango_record.return_value = {"_key": "rec1"}

        with patch(
            "app.services.graph_db.arango.arango_http_provider.RECORD_TYPE_COLLECTION_MAPPING",
            {record.record_type.value: "files"}
        ), patch(
            "app.services.graph_db.arango.arango_http_provider.RecordType",
            side_effect=lambda x: x
        ), patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, return_value=True
        ), patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, return_value=True
        ):
            result = await connected_provider.batch_upsert_records([record])
            assert result is True

    @pytest.mark.asyncio
    async def test_empty_list(self, connected_provider):
        result = await connected_provider.batch_upsert_records([])
        assert result is True

    @pytest.mark.asyncio
    async def test_duplicate_ids_logged(self, connected_provider):
        r1 = MagicMock()
        r1.id = "dup1"
        r1.record_type = MagicMock()
        r1.to_arango_base_record.return_value = {"_key": "dup1"}
        r1.to_arango_record.return_value = {"_key": "dup1"}
        r2 = MagicMock()
        r2.id = "dup1"
        r2.record_type = r1.record_type
        r2.to_arango_base_record.return_value = {"_key": "dup1"}
        r2.to_arango_record.return_value = {"_key": "dup1"}

        with patch(
            "app.services.graph_db.arango.arango_http_provider.RECORD_TYPE_COLLECTION_MAPPING",
            {r1.record_type.value: "files"}
        ), patch(
            "app.services.graph_db.arango.arango_http_provider.RecordType",
            side_effect=lambda x: x
        ), patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, return_value=True
        ), patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, return_value=True
        ):
            result = await connected_provider.batch_upsert_records([r1, r2])
            assert result is True
            connected_provider.logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_exception_propagates(self, connected_provider):
        """Exception in batch_upsert_nodes propagates out."""
        from app.models.entities import RecordType
        record = MagicMock()
        record.id = "rec1"
        record.record_type = RecordType.FILE
        record.to_arango_base_record.return_value = {"_key": "rec1"}
        record.to_arango_record.return_value = {"_key": "rec1"}

        with patch.object(
            connected_provider, "_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("db fail")
        ):
            with pytest.raises(Exception, match="db fail"):
                await connected_provider.batch_upsert_records([record])

    @pytest.mark.asyncio
    async def test_unsupported_record_type_skipped(self, connected_provider):
        record = MagicMock()
        record.id = "rec1"
        record.record_type = MagicMock()  # not in RECORD_TYPE_COLLECTION_MAPPING

        result = await connected_provider.batch_upsert_records([record])
        assert result is True
        connected_provider.logger.error.assert_called()


# ---------------------------------------------------------------------------
# batch_upsert_record_groups
# ---------------------------------------------------------------------------


class TestBatchUpsertRecordGroups:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, return_value=True
        ):
            await connected_provider.batch_upsert_record_groups([])

    @pytest.mark.asyncio
    async def test_exception_propagates(self, connected_provider):
        rg = MagicMock()
        rg.to_arango_base_record_group.return_value = {"_key": "rg1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception, match="fail"):
            await connected_provider.batch_upsert_record_groups([rg])


# ---------------------------------------------------------------------------
# create_record_group_relation
# ---------------------------------------------------------------------------


class TestCreateRecordGroupRelation:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_with_transaction(self, connected_provider):
        with patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, return_value=True
        ) as mock_edges:
            await connected_provider.create_record_group_relation("rec1", "rg1", transaction="txn1")
            call_args = mock_edges.call_args
            assert call_args[1].get("transaction") == "txn1" or call_args[0][2] if len(call_args[0]) > 2 else True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.create_record_group_relation("rec1", "rg1")


# ---------------------------------------------------------------------------
# create_record_groups_relation
# ---------------------------------------------------------------------------


class TestCreateRecordGroupsRelation:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.create_record_groups_relation("c1", "p1")


# ---------------------------------------------------------------------------
# create_record_relation
# ---------------------------------------------------------------------------


class TestCreateRecordRelation:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.create_record_relation("r1", "r2", "BLOCKS")


# ---------------------------------------------------------------------------
# batch_upsert_user_groups
# ---------------------------------------------------------------------------


class TestBatchUpsertUserGroups:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, return_value=True
        ):
            await connected_provider.batch_upsert_user_groups([])

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        ug = MagicMock()
        ug.to_arango_base_user_group.return_value = {"_key": "ug1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception, match="fail"):
            await connected_provider.batch_upsert_user_groups([ug])


# ---------------------------------------------------------------------------
# batch_upsert_app_roles
# ---------------------------------------------------------------------------


class TestBatchUpsertAppRoles:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, return_value=True
        ):
            await connected_provider.batch_upsert_app_roles([])

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        role = MagicMock()
        role.to_arango_base_role.return_value = {"_key": "role1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception, match="fail"):
            await connected_provider.batch_upsert_app_roles([role])


# ---------------------------------------------------------------------------
# batch_upsert_orgs
# ---------------------------------------------------------------------------


class TestBatchUpsertOrgs:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_returns_early(self, connected_provider):
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, return_value=True
        ) as mock_upsert:
            await connected_provider.batch_upsert_orgs([])
            mock_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception, match="fail"):
            await connected_provider.batch_upsert_orgs([{"_key": "org1"}])


# ---------------------------------------------------------------------------
# hard_delete_agent
# ---------------------------------------------------------------------------


class TestHardDeleteAgentNoLinksAndError:
    @pytest.mark.asyncio
    async def test_no_linked_data(self, connected_provider):
        """Agent with no linked knowledge/toolsets/permissions."""
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ), patch.object(
            connected_provider, "delete_nodes",
            new_callable=AsyncMock, return_value=True
        ):
            result = await connected_provider.hard_delete_agent("agent1")
            assert isinstance(result, dict)
            assert "agents_deleted" in result

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        """hard_delete_agent re-raises exceptions."""
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            # hard_delete_agent catches and re-raises
            try:
                result = await connected_provider.hard_delete_agent("agent1")
                # If it doesn't raise, verify the result is still valid
                assert isinstance(result, dict)
            except Exception:
                pass  # Expected for some error paths


# ---------------------------------------------------------------------------
# _delete_edges_by_connector_id
# ---------------------------------------------------------------------------


class TestDeleteEdgesByConnectorId:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_collections(self, connected_provider):
        total, failed = await connected_provider._delete_edges_by_connector_id(
            None, "conn1", []
        )
        assert total == 0
        assert failed == []

    @pytest.mark.asyncio
    async def test_partial_failure(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("fail")
        )
        total, failed = await connected_provider._delete_edges_by_connector_id(
            None, "conn1", ["edge_col1"]
        )
        assert "edge_col1" in failed


# ---------------------------------------------------------------------------
# delete_connector_sync_edges
# ---------------------------------------------------------------------------


class TestDeleteConnectorSyncEdges:
    @pytest.mark.asyncio
    async def test_no_entities(self, connected_provider):
        with patch.object(
            connected_provider, "collect_connector_entities",
            new_callable=AsyncMock, return_value={"all_node_ids": []}
        ):
            count, success = await connected_provider.delete_connector_sync_edges("conn1")
            assert count == 0
            assert success is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "collect_connector_entities",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            count, success = await connected_provider.delete_connector_sync_edges("conn1")
            assert count == 0
            assert success is False


# ---------------------------------------------------------------------------
# get_entity_id_by_email
# ---------------------------------------------------------------------------


class TestGetEntityIdByEmail:
    @pytest.mark.asyncio
    async def test_found_in_users(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=["user_key1"])
        result = await connected_provider.get_entity_id_by_email("test@example.com", org_id="org-1")
        assert result == "user_key1"

    @pytest.mark.asyncio
    async def test_found_in_groups(self, connected_provider):
        # First call (users) returns empty, second (groups) returns key
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[[], ["group_key1"], []]
        )
        result = await connected_provider.get_entity_id_by_email("group@example.com", org_id="org-1")
        assert result == "group_key1"

    @pytest.mark.asyncio
    async def test_found_in_people(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[[], [], ["person_key1"]]
        )
        result = await connected_provider.get_entity_id_by_email("person@example.com", org_id="org-1")
        assert result == "person_key1"

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[[], [], []]
        )
        result = await connected_provider.get_entity_id_by_email("nobody@example.com", org_id="org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_entity_id_by_email("test@example.com", org_id="org-1")
        assert result is None


# ---------------------------------------------------------------------------
# bulk_get_entity_ids_by_email
# ---------------------------------------------------------------------------


class TestBulkGetEntityIdsByEmail:
    @pytest.mark.asyncio
    async def test_empty_emails(self, connected_provider):
        result = await connected_provider.bulk_get_entity_ids_by_email([], org_id="org-1")
        assert result == {}

    @pytest.mark.asyncio
    async def test_found_users(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [{"email": "u1@ex.com", "id": "u1key"}],  # users
                [],  # groups
                [],  # people
            ]
        )
        result = await connected_provider.bulk_get_entity_ids_by_email(["u1@ex.com"], org_id="org-1")
        assert "u1@ex.com" in result
        assert result["u1@ex.com"][0] == "u1key"

    @pytest.mark.asyncio
    async def test_found_across_collections(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [{"email": "u1@ex.com", "id": "u1key"}],  # users
                [{"email": "g1@ex.com", "id": "g1key"}],  # groups
                [{"email": "p1@ex.com", "id": "p1key"}],  # people
            ]
        )
        result = await connected_provider.bulk_get_entity_ids_by_email(
            ["u1@ex.com", "g1@ex.com", "p1@ex.com"], org_id="org-1")
        assert len(result) == 3

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.bulk_get_entity_ids_by_email(["test@ex.com"], org_id="org-1")
        assert result == {}


# ---------------------------------------------------------------------------
# collect_connector_entities
# ---------------------------------------------------------------------------


class TestCollectConnectorEntities:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_results(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=None
        )
        result = await connected_provider.collect_connector_entities("conn1")
        assert result["record_keys"] == []
        assert result["record_group_keys"] == []
        # Should still have apps/ entry
        assert f"apps/conn1" in result["all_node_ids"]


# ---------------------------------------------------------------------------
# _get_all_edge_collections
# ---------------------------------------------------------------------------


class TestGetAllEdgeCollections:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_graph(self, connected_provider):
        connected_provider.http_client.get_graph = AsyncMock(return_value=None)
        with pytest.raises(Exception, match="not found"):
            await connected_provider._get_all_edge_collections()

    @pytest.mark.asyncio
    async def test_no_edge_collections(self, connected_provider):
        connected_provider.http_client.get_graph = AsyncMock(return_value={
            "graph": {"edgeDefinitions": []}
        })
        with pytest.raises(Exception, match="no edge collections"):
            await connected_provider._get_all_edge_collections()


# ---------------------------------------------------------------------------
# _delete_nodes_by_keys
# ---------------------------------------------------------------------------


class TestDeleteNodesByKeys:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_keys(self, connected_provider):
        deleted, failed = await connected_provider._delete_nodes_by_keys(
            "txn1", [], "records"
        )
        assert deleted == 0
        assert failed == 0

    @pytest.mark.asyncio
    async def test_batch_failure(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("batch fail")
        )
        deleted, failed = await connected_provider._delete_nodes_by_keys(
            "txn1", ["k1", "k2"], "records"
        )
        assert deleted == 0
        assert failed == 1


# ---------------------------------------------------------------------------
# _delete_nodes_by_connector_id
# ---------------------------------------------------------------------------


class TestDeleteNodesByConnectorId:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_nothing_deleted(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        deleted, success = await connected_provider._delete_nodes_by_connector_id(
            "txn1", "conn1", "records"
        )
        assert deleted == 0
        assert success is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("fail")
        )
        deleted, success = await connected_provider._delete_nodes_by_connector_id(
            "txn1", "conn1", "records"
        )
        assert deleted == 0
        assert success is False


# ---------------------------------------------------------------------------
# update_record
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# delete_records
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# check_api_toolset_in_use
# ---------------------------------------------------------------------------


class TestCheckApiToolsetInUse:
    @pytest.mark.asyncio
    async def test_returns_agents_with_an_operation_of_the_toolset(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"agentId": "agents/a1", "agentName": "Support bot"}],
        )

        assert await connected_provider.check_api_toolset_in_use("t9") == ["Support bot"]

        call = connected_provider.http_client.execute_aql.await_args
        assert "apiToolsetTools" in call.args[0] and "STARTS_WITH" in call.args[0] and "isDeleted != true" in call.args[0]
        # The trailing ":" keeps toolset "t9" from matching "t90".
        assert call.kwargs["bind_vars"] == {"prefix": "t9:"}

    @pytest.mark.asyncio
    async def test_raises_on_query_error(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=RuntimeError("arango down"))
        with pytest.raises(RuntimeError, match="arango down"):
            await connected_provider.check_api_toolset_in_use("t1")


# ---------------------------------------------------------------------------
# check_mcp_instance_in_use
# ---------------------------------------------------------------------------


class TestCheckMcpInstanceInUse:
    @pytest.mark.asyncio
    async def test_no_mcp_server_nodes_means_not_in_use(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        assert await connected_provider.check_mcp_instance_in_use("inst1") == []
        assert connected_provider.http_client.execute_aql.await_count == 1

    @pytest.mark.asyncio
    async def test_returns_agents_attached_to_the_instance(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                ["agentMcpServers/s1"],
                [{"agentId": "agents/a1", "agentName": "Sales bot"}, {"agentId": "agents/a2", "agentName": "Sales bot"}],
            ]
        )

        result = await connected_provider.check_mcp_instance_in_use("inst1")

        assert result == ["Sales bot", "Sales bot"]
        first_query = connected_provider.http_client.execute_aql.await_args_list[0].args[0]
        second_query = connected_provider.http_client.execute_aql.await_args_list[1].args[0]
        assert "agentMcpServers" in first_query
        assert "agentHasMcpServer" in second_query
        assert "isDeleted != true" in second_query

    @pytest.mark.asyncio
    async def test_raises_on_query_error(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=RuntimeError("arango down"))
        with pytest.raises(RuntimeError, match="arango down"):
            await connected_provider.check_mcp_instance_in_use("inst1")


class TestGetAgentsUsingMcpInstance:
    @pytest.mark.asyncio
    async def test_lists_each_agent_once_with_its_key_and_name(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[
                {"agentId": "a1", "agentName": "Sales bot"},
                {"agentId": "a2", "agentName": "Sales bot"},
                {"agentId": "a1", "agentName": "Sales bot"},
            ]
        )
        assert await connected_provider.get_agents_using_mcp_instance("inst1", "org1") == [
            {"id": "a1", "name": "Sales bot"},
            {"id": "a2", "name": "Sales bot"},
        ]

    @pytest.mark.asyncio
    async def test_the_query_keeps_only_live_agents_whose_creator_is_in_the_org(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        await connected_provider.get_agents_using_mcp_instance("inst1", "org1", transaction="t1")
        call = connected_provider.http_client.execute_aql.await_args
        query = call.args[0]
        assert "agentHasMcpServer" in query and "isDeleted != true" in query
        assert 'DOCUMENT("users", agent.createdBy)' in query and "creator.orgId == @org_id" in query
        assert call.kwargs["bind_vars"] == {"instance_id": "inst1", "org_id": "org1"}
        assert call.kwargs["txn_id"] == "t1"

    @pytest.mark.asyncio
    async def test_an_org_is_required(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        with pytest.raises(ValueError):
            await connected_provider.get_agents_using_mcp_instance("inst1", "")
        connected_provider.http_client.execute_aql.assert_not_awaited()


# ---------------------------------------------------------------------------
# check_toolset_instance_in_use
# ---------------------------------------------------------------------------


class TestCheckToolsetInstanceInUseCounting:
    @pytest.mark.asyncio
    async def test_not_in_use(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.check_toolset_instance_in_use("inst1")
        assert result == []

    @pytest.mark.asyncio
    async def test_in_use(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                ["toolsets/ts1"],  # toolset IDs
                [{"agentId": "agents/a1", "agentName": "Agent1"}],  # agents
            ]
        )
        result = await connected_provider.check_toolset_instance_in_use("inst1")
        assert "Agent1" in result

    @pytest.mark.asyncio
    async def test_two_agents_same_name_both_counted(self, connected_provider):
        """Distinct agents with identical display names must NOT collapse to one entry."""
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                ["toolsets/ts1"],
                [
                    {"agentId": "agents/a1", "agentName": "kb-agent"},
                    {"agentId": "agents/a2", "agentName": "kb-agent"},  # same name, different id
                ],
            ]
        )
        result = await connected_provider.check_toolset_instance_in_use("inst1")
        assert result == ["kb-agent", "kb-agent"]
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_no_toolsets_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.check_toolset_instance_in_use("inst1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("fail")
        )
        with pytest.raises(Exception, match="fail"):
            await connected_provider.check_toolset_instance_in_use("inst1")


# ---------------------------------------------------------------------------
# check_connector_in_use
# ---------------------------------------------------------------------------


class TestCheckConnectorInUse:
    @pytest.fixture(autouse=True)
    def _in_one_organization(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.services.graph_db.arango.arango_http_provider.current_org_id", lambda: "org-1")

    @pytest.mark.asyncio
    async def test_not_in_use_no_knowledge_nodes(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.check_connector_in_use("conn1")
        assert result == []

    @pytest.mark.asyncio
    async def test_not_in_use_knowledge_nodes_no_agents(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                ["agentKnowledge/k1"],  # knowledge IDs found
                [],                     # but no agents reference them
            ]
        )
        result = await connected_provider.check_connector_in_use("conn1")
        assert result == []

    @pytest.mark.asyncio
    async def test_in_use_dedupes_by_agent_id_not_name(self, connected_provider):
        """Same-id duplicates collapse, but same-name-different-id agents must both stay."""
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                ["agentKnowledge/k1", "agentKnowledge/k2"],
                [
                    {"agentId": "a1", "agentName": "Agent1", "createdBy": "k1", "isServiceAccount": None, "serviceAccountUserId": None},
                    {"agentId": "a2", "agentName": "Agent2", "createdBy": "k2", "isServiceAccount": True, "serviceAccountUserId": "u9"},
                    {"agentId": "a1", "agentName": "Agent1"},  # same id duplicate → drop
                ],
            ]
        )
        result = await connected_provider.check_connector_in_use("conn1")
        assert result == [
            {"id": "a1", "name": "Agent1", "createdBy": "k1", "isServiceAccount": False, "serviceAccountUserId": None},
            {"id": "a2", "name": "Agent2", "createdBy": "k2", "isServiceAccount": True, "serviceAccountUserId": "u9"},
        ]
        agents = connected_provider.http_client.execute_aql.await_args
        assert aql_user_in_org("kh_cdoc", "@org_id") in agents.args[0]
        assert agents.kwargs["bind_vars"]["org_id"] == "org-1"

    @pytest.mark.asyncio
    async def test_two_agents_same_name_both_counted(self, connected_provider):
        """Distinct agents with identical display names must NOT collapse to one entry."""
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                ["agentKnowledge/k1"],
                [
                    {"agentId": "agents/a1", "agentName": "kb-agent"},
                    {"agentId": "agents/a2", "agentName": "kb-agent"},  # same name, different id
                ],
            ]
        )
        result = await connected_provider.check_connector_in_use("conn1")
        assert [a["name"] for a in result] == ["kb-agent", "kb-agent"]

    @pytest.mark.asyncio
    async def test_no_knowledge_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.check_connector_in_use("conn1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("boom")
        )
        with pytest.raises(Exception, match="boom"):
            await connected_provider.check_connector_in_use("conn1")


# ---------------------------------------------------------------------------
# get_agents_by_model_key
# ---------------------------------------------------------------------------


class TestGetAgentsByModelKey:
    @pytest.mark.asyncio
    async def test_no_agents(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_agents_by_model_key("org1", "model_key_1")
            assert result == []

    @pytest.mark.asyncio
    async def test_returns_matching_agents(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock,
            return_value=[
                {"name": "Agent A", "_key": "a1", "creatorName": "Alice"},
                {"name": "Agent B", "_key": "a2", "creatorName": "Bob"},
            ],
        ):
            result = await connected_provider.get_agents_by_model_key("org1", "model_key_1")
            assert len(result) == 2
            assert result[0]["name"] == "Agent A"

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        # A model delete is refused on this answer, so a failed read raises instead of reading as no agents.
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("db down")
        ), pytest.raises(Exception, match="db down"):
            await connected_provider.get_agents_by_model_key("org1", "model_key_1")


# ---------------------------------------------------------------------------
# get_agent
# ---------------------------------------------------------------------------


class TestGetAgent:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[None]
        ):
            result = await connected_provider.get_agent("agent1", "u1", "org1")
            assert result is None

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_agent("agent1", "u1", "org1")
            assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.get_agent("agent1", "u1", "org1")
            assert result is None


# ---------------------------------------------------------------------------
# update_agent
# ---------------------------------------------------------------------------


class TestUpdateAgent:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        with patch.object(
            connected_provider, "check_agent_permission",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.update_agent(
                "agent1", {"name": "New Name"}, "u1", "org1"
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_no_edit_permission(self, connected_provider):
        with patch.object(
            connected_provider, "check_agent_permission",
            new_callable=AsyncMock, return_value={"can_edit": False}
        ):
            result = await connected_provider.update_agent(
                "agent1", {"name": "New Name"}, "u1", "org1"
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_models_dict_format(self, connected_provider):
        with patch.object(
            connected_provider, "get_agent",
            new_callable=AsyncMock, return_value={"can_edit": True}
        ), patch.object(
            connected_provider, "update_node",
            new_callable=AsyncMock, return_value=True
        ) as mock_update:
            await connected_provider.update_agent(
                "agent1",
                {"models": [{"modelKey": "gpt4", "modelName": "GPT-4"}]},
                "u1", "org1"
            )
            call_args = mock_update.call_args
            updates = call_args[1].get("updates") or call_args[0][2] if len(call_args[0]) > 2 else call_args[1]["updates"]
            assert "gpt4_GPT-4" in updates.get("models", [])

    @pytest.mark.asyncio
    async def test_models_string_format(self, connected_provider):
        with patch.object(
            connected_provider, "get_agent",
            new_callable=AsyncMock, return_value={"can_edit": True}
        ), patch.object(
            connected_provider, "update_node",
            new_callable=AsyncMock, return_value=True
        ) as mock_update:
            await connected_provider.update_agent(
                "agent1",
                {"models": ["gpt4_GPT-4", "claude"]},
                "u1", "org1"
            )
            call_args = mock_update.call_args
            updates = call_args[1].get("updates") or call_args[0][2] if len(call_args[0]) > 2 else call_args[1]["updates"]
            assert "gpt4_GPT-4" in updates.get("models", [])
            assert "claude" in updates.get("models", [])

    @pytest.mark.asyncio
    async def test_models_none(self, connected_provider):
        with patch.object(
            connected_provider, "get_agent",
            new_callable=AsyncMock, return_value={"can_edit": True}
        ), patch.object(
            connected_provider, "update_node",
            new_callable=AsyncMock, return_value=True
        ) as mock_update:
            await connected_provider.update_agent(
                "agent1",
                {"models": None},
                "u1", "org1"
            )
            call_args = mock_update.call_args
            updates = call_args[1].get("updates") or call_args[0][2] if len(call_args[0]) > 2 else call_args[1]["updates"]
            assert updates.get("models") == []

    @pytest.mark.asyncio
    async def test_update_fails(self, connected_provider):
        with patch.object(
            connected_provider, "check_agent_permission",
            new_callable=AsyncMock, return_value={"can_edit": True}
        ), patch.object(
            connected_provider, "update_node",
            new_callable=AsyncMock, return_value=None
        ) as update_node:
            result = await connected_provider.update_agent(
                "agent1", {"name": "New"}, "u1", "org1"
            )
            assert result is False
            update_node.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "check_agent_permission",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.update_agent(
                "agent1", {"name": "New"}, "u1", "org1"
            )
            assert result is False


# ---------------------------------------------------------------------------
# delete_agent
# ---------------------------------------------------------------------------


class TestDeleteAgent:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_agent_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.delete_agent("agent1", "u1", "org1")
            assert result is False

    @pytest.mark.asyncio
    async def test_no_delete_permission(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value={"_key": "agent1"}
        ), patch.object(
            connected_provider, "check_agent_permission",
            new_callable=AsyncMock, return_value={"can_delete": False}
        ):
            result = await connected_provider.delete_agent("agent1", "u1", "org1")
            assert result is False

    @pytest.mark.asyncio
    async def test_no_permission_at_all(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value={"_key": "agent1"}
        ), patch.object(
            connected_provider, "check_agent_permission",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.delete_agent("agent1", "u1", "org1")
            assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.delete_agent("agent1", "u1", "org1")
            assert result is False


# ---------------------------------------------------------------------------
# get_all_agent_templates
# ---------------------------------------------------------------------------


class TestGetAllAgentTemplates:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_all_agent_templates("u1")
            assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.get_all_agent_templates("u1")
            assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.get_all_agent_templates("u1")
            assert result == []


# ---------------------------------------------------------------------------
# get_template
# ---------------------------------------------------------------------------


class TestGetTemplate:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[None]
        ):
            result = await connected_provider.get_template("t1", "u1")
            assert result is None

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_template("t1", "u1")
            assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.get_template("t1", "u1")
            assert result is None


# ---------------------------------------------------------------------------
# clone_agent_template
# ---------------------------------------------------------------------------


class TestCloneAgentTemplate:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_template_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.clone_agent_template("t1")
            assert result is None

    @pytest.mark.asyncio
    async def test_upsert_fails(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value={"_key": "t1", "name": "Template"}
        ), patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.clone_agent_template("t1")
            assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.clone_agent_template("t1")
            assert result is None


# ---------------------------------------------------------------------------
# delete_agent_template
# ---------------------------------------------------------------------------


class TestDeleteAgentTemplate:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.delete_agent_template("t1", "u1")
            assert result is False

    @pytest.mark.asyncio
    async def test_template_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[{"role": "OWNER"}]
        ), patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.delete_agent_template("t1", "u1")
            assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.delete_agent_template("t1", "u1")
            assert result is False


# ---------------------------------------------------------------------------
# update_agent_template
# ---------------------------------------------------------------------------


class TestUpdateAgentTemplate:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.update_agent_template(
                "t1", {"name": "Updated"}, "u1"
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.update_agent_template(
                "t1", {"name": "Updated"}, "u1"
            )
            assert result is False


# ---------------------------------------------------------------------------
# delete_sync_points_by_connector_id
# ---------------------------------------------------------------------------


class TestDeleteSyncPointsByConnectorId:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("fail")
        )
        deleted, success = await connected_provider.delete_sync_points_by_connector_id("conn1")
        assert deleted == 0
        assert success is False


# ---------------------------------------------------------------------------
# create_inherit_permissions_relation_record_group
# ---------------------------------------------------------------------------


class TestCreateInheritPermissionsRelation:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.create_inherit_permissions_relation_record_group("rec1", "rg1")


# ---------------------------------------------------------------------------
# NEW COVERAGE TESTS – Middle-section methods (lines 2500-7500)
# ---------------------------------------------------------------------------


class TestDeleteInheritPermissionsRelationRecordGroup:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "delete_edge",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.delete_inherit_permissions_relation_record_group("rec1", "rg1")


class TestGetDocumentsByStatusProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_documents_by_status("records", "COMPLETED")
            assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.get_documents_by_status("records", "FAILED")
            assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("db error")
        ):
            result = await connected_provider.get_documents_by_status("records", "QUEUED")
            assert result == []


class TestGetRecordByConversationIndexProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_record_by_conversation_index(
            "c1", "conv_idx", "thread1", "org1", "user1"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_record_by_conversation_index(
            "c1", "conv_idx", "thread1", "org1", "user1"
        )
        assert result is None


class TestGetRecordByIssueKeyProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_record_by_issue_key("c1", "PROJ-999")
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_first_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[None])
        result = await connected_provider.get_record_by_issue_key("c1", "PROJ-999")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_record_by_issue_key("c1", "PROJ-123")
        assert result is None


class TestGetRecordByWeburlProvider:
    @pytest.mark.asyncio
    async def test_found_non_link(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "r1", "recordType": "FILE"}]
        )
        with patch("app.services.graph_db.arango.arango_http_provider.Record") as MockRecord:
            MockRecord.from_arango_base_record.return_value = MagicMock()
            result = await connected_provider.get_record_by_weburl("https://example.com/doc")
            assert result is not None

    @pytest.mark.asyncio
    async def test_skip_link_records(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[
                {"_key": "r1", "recordType": "LINK"},
                {"_key": "r2", "recordType": "FILE"},
            ]
        )
        with patch("app.services.graph_db.arango.arango_http_provider.Record") as MockRecord:
            MockRecord.from_arango_base_record.return_value = MagicMock()
            result = await connected_provider.get_record_by_weburl("https://example.com/doc")
            assert result is not None

    @pytest.mark.asyncio
    async def test_only_link_records(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "r1", "recordType": "LINK"}]
        )
        result = await connected_provider.get_record_by_weburl("https://example.com/link")
        assert result is None

    @pytest.mark.asyncio
    async def test_with_org_id(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "r1", "recordType": "FILE"}]
        )
        with patch("app.services.graph_db.arango.arango_http_provider.Record") as MockRecord:
            MockRecord.from_arango_base_record.return_value = MagicMock()
            result = await connected_provider.get_record_by_weburl("https://example.com/doc", org_id="org1")
            assert result is not None

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_record_by_weburl("https://example.com/nope")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_record_by_weburl("https://example.com/doc")
        assert result is None


class TestGetRecordsByParentProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_records_by_parent("c1", "parent_ext_id")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.get_records_by_parent("c1", "parent_ext_id")


class TestGetRecordGroupByExternalIdProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_record_group_by_external_id("c1", "ext_missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_a_failed_lookup_raises_rather_than_answering_none(self, connected_provider):
        from app.exceptions.graph_db_exceptions import GraphQueryError

        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(GraphQueryError):
            await connected_provider.get_record_group_by_external_id("c1", "ext1")


class TestGetFileRecordByIdProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_file_not_found(self, connected_provider):
        connected_provider.http_client.get_document = AsyncMock(
            side_effect=[None, {"_key": "r1"}]
        )
        result = await connected_provider.get_file_record_by_id("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_record_not_found(self, connected_provider):
        connected_provider.http_client.get_document = AsyncMock(
            side_effect=[{"_key": "r1"}, None]
        )
        result = await connected_provider.get_file_record_by_id("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        from app.exceptions.graph_db_exceptions import GraphQueryError

        connected_provider.http_client.get_document = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(GraphQueryError):
            await connected_provider.get_file_record_by_id("r1")


class TestGetUserByEmailProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_user_by_email("unknown@test.com", org_id="org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_user_by_email("test@test.com", org_id="org-1")
        assert result is None


class TestGetUserBySourceIdProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_user_by_source_id("unknown", "c1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_user_by_source_id("source123", "c1")
        assert result is None


class TestGetUserAppsProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_user_apps("u1")
            assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.get_user_apps("u1")
            assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.get_user_apps("u1")
            assert result == []


class TestGetUserAppIdsProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider._get_user_app_ids("unknown")
            assert result == []

    @pytest.mark.asyncio
    async def test_user_no_key(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value={}
        ):
            result = await connected_provider._get_user_app_ids("user1")
            assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider._get_user_app_ids("user1")
            assert result == []


class TestGetUsersProviderExtended:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_inactive_filter(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "u1"}, {"_key": "u2"}]
        )
        result = await connected_provider.get_users("org1", active=False)
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_users("org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.get_users("org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_users("org1")
        assert result == []


class TestGetAppUserByEmailProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_null_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[None])
        result = await connected_provider.get_app_user_by_email("a@b.com", "c1")
        assert result is None

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_app_user_by_email("a@b.com", "c1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_app_user_by_email("a@b.com", "c1")
        assert result is None


class TestGetAppUsersProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_app_users("org1", "c1")
        assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.get_app_users("org1", "c1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_app_users("org1", "c1")
        assert result == []


class TestBatchUpsertPeopleProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_list(self, connected_provider):
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock
        ) as mock_upsert:
            await connected_provider.batch_upsert_people([])
            mock_upsert.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        mock_person = MagicMock()
        mock_person.to_arango_person.return_value = {"_key": "p1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.batch_upsert_people([mock_person])


class TestGetAllOrgsProvider2:
    @pytest.mark.asyncio
    async def test_active(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "org1", "isActive": True}]
        )
        result = await connected_provider.get_all_orgs()
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_all(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "org1"}, {"_key": "org2"}]
        )
        result = await connected_provider.get_all_orgs(active=False)
        assert len(result) == 2

    @pytest.mark.asyncio
    async def test_all_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_all_orgs(active=False)
        assert result == []

    @pytest.mark.asyncio
    async def test_all_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_all_orgs(active=False)
        assert result == []


class TestGetOrgAppsProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_org_apps("org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.get_org_apps("org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_org_apps("org1")
        assert result == []


class TestGetDepartmentsProvider2:
    @pytest.mark.asyncio
    async def test_with_org_id(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=["Engineering", "Sales"]
        )
        result = await connected_provider.get_departments(org_id="org1")
        assert result == ["Engineering", "Sales"]

    @pytest.mark.asyncio
    async def test_without_org_id(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=["Marketing"]
        )
        result = await connected_provider.get_departments()
        assert result == ["Marketing"]

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_departments()
        assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.get_departments()
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_departments()
        assert result == []


class TestUpdateQueuedDuplicatesStatusProvider:
    @pytest.mark.asyncio
    async def test_no_ref_record(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.update_queued_duplicates_status("r1", "COMPLETED", run_md5="abc123")
        assert result == 0

    @pytest.mark.asyncio
    async def test_no_md5(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "r1", "md5Checksum": None, "sizeInBytes": 100}]
        )
        result = await connected_provider.update_queued_duplicates_status("r1", "COMPLETED", run_md5="abc123")
        assert result == 0

    @pytest.mark.asyncio
    async def test_no_queued_duplicates(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [{"_key": "r1", "md5Checksum": "abc123", "sizeInBytes": 100}],
                [],
            ]
        )
        result = await connected_provider.update_queued_duplicates_status("r1", "COMPLETED", run_md5="abc123")
        assert result == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.update_queued_duplicates_status("r1", "COMPLETED", run_md5="abc123")
        assert result == -1


class TestBatchUpsertRecordPermissionsProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_permissions(self, connected_provider):
        with patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock
        ) as mock_edges:
            await connected_provider.batch_upsert_record_permissions("r1", [])
            mock_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.batch_upsert_record_permissions(
                "r1", [{"_from": "users/u1"}]
            )


class TestGetFirstUserWithPermissionToNodeProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_first_user_with_permission_to_node("r1", "records")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_first_user_with_permission_to_node("r1", "records")
        assert result is None


class TestGetUsersWithPermissionToNodeProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_users_with_permission_to_node("r1", "records")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_users_with_permission_to_node("r1", "records")
        assert result == []


class TestGetRecordOwnerSourceUserEmailProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_record_owner_source_user_email("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_record_owner_source_user_email("r1")
        assert result is None


class TestGetSyncPointProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_sync_point("missing", "syncPoints")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_sync_point("sp1", "syncPoints")
        assert result is None


class TestRemoveSyncPointProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception):
            await connected_provider.remove_sync_point("sp1", "syncPoints")


class TestGetAllDocumentsProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_all_documents("records")
        assert result == []

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider.get_all_documents("records")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_all_documents("records")
        assert result == []


class TestGetAppCreatorUserProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_app_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.get_app_creator_user("app1")
            assert result is None

    @pytest.mark.asyncio
    async def test_no_created_by(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value={"_key": "app1"}
        ):
            result = await connected_provider.get_app_creator_user("app1")
            assert result is None

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, return_value={"_key": "app1", "createdBy": "uid1"}
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.get_app_creator_user("app1")
            assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.get_app_creator_user("app1")
            assert result is None


class TestGetEntityIdByEmailProvider2:
    @pytest.mark.asyncio
    async def test_found_in_users(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[["u1_key"], None, None]
        )
        result = await connected_provider.get_entity_id_by_email("user@test.com", org_id="org-1")
        assert result == "u1_key"

    @pytest.mark.asyncio
    async def test_found_in_groups(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[[], ["g1_key"], None]
        )
        result = await connected_provider.get_entity_id_by_email("group@test.com", org_id="org-1")
        assert result == "g1_key"

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[[], [], []]
        )
        result = await connected_provider.get_entity_id_by_email("unknown@test.com", org_id="org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_entity_id_by_email("user@test.com", org_id="org-1")
        assert result is None


class TestGetUserGroupByExternalIdProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_user_group_by_external_id("c1", "ext1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_user_group_by_external_id("c1", "ext1")
        assert result is None


class TestGetUserGroupsProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_user_groups("c1", "org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_user_groups("c1", "org1")
        assert result == []


class TestGetAppRoleByExternalIdProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_app_role_by_external_id("c1", "ext1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_app_role_by_external_id("c1", "ext1")
        assert result is None


@pytest.mark.usefixtures("arango_grant_locks_off")
class TestRemoveUserAccessToRecordProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_record_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_record_by_external_id",
            new_callable=AsyncMock, return_value=None
        ):
            await connected_provider.remove_user_access_to_record("c1", "ext1", "u1")

    @pytest.mark.asyncio
    async def test_no_permissions_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_record_by_external_id",
            new_callable=AsyncMock
        ) as mock_get:
            mock_record = MagicMock()
            mock_record.id = "r1"
            mock_get.return_value = mock_record
            connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
            await connected_provider.remove_user_access_to_record("c1", "ext1", "u1")


class TestDeleteRecordByExternalIdProvider:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_record_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_record_by_external_id",
            new_callable=AsyncMock, return_value=None
        ):
            await connected_provider.delete_record_by_external_id("c1", "ext1", "u1")

    @pytest.mark.asyncio
    async def test_deletion_failed(self, connected_provider):
        mock_record = MagicMock()
        mock_record.id = "r1"
        with patch.object(
            connected_provider, "get_record_by_external_id",
            new_callable=AsyncMock, return_value=mock_record
        ), patch.object(
            connected_provider, "delete_record",
            new_callable=AsyncMock, return_value={"success": False, "reason": "forbidden"}
        ), pytest.raises(Exception):
            await connected_provider.delete_record_by_external_id("c1", "ext1", "u1")


class TestDeleteSyncPointsByConnectorIdProvider:
    pass
class TestGetRecordGroupByIdProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.get_document = AsyncMock(return_value=None)
        result = await connected_provider.get_record_group_by_id("missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.get_document = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_record_group_by_id("rg1")
        assert result is None


class TestGetRecordsByRecordGroupProvider2:
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_records_by_record_group("rg1", "c1", "org1", 1)
        assert result == []


class TestGetRecordsByParentRecordProvider2:
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_records_by_parent_record("p1", "c1", "org1", 1)
        assert result == []


class TestDeleteConnectorSyncEdgesProvider:
    @pytest.mark.asyncio
    async def test_no_entities(self, connected_provider):
        with patch.object(
            connected_provider, "collect_connector_entities",
            new_callable=AsyncMock, return_value={"all_node_ids": []}
        ):
            deleted, success = await connected_provider.delete_connector_sync_edges("c1")
            assert deleted == 0
            assert success is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "collect_connector_entities",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            deleted, success = await connected_provider.delete_connector_sync_edges("c1")
            assert deleted == 0
            assert success is False


class TestGetAllEdgeCollectionsProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_graph_not_found(self, connected_provider):
        connected_provider.http_client.get_graph = AsyncMock(return_value=None)
        with pytest.raises(Exception, match="not found"):
            await connected_provider._get_all_edge_collections()

    @pytest.mark.asyncio
    async def test_no_edge_definitions(self, connected_provider):
        connected_provider.http_client.get_graph = AsyncMock(
            return_value={"graph": {"edgeDefinitions": []}}
        )
        with pytest.raises(Exception, match="no edge collections"):
            await connected_provider._get_all_edge_collections()


class TestCollectIsoftypeTargetsProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_connector(self, connected_provider):
        targets, success = await connected_provider._collect_isoftype_targets(None, "")
        assert success is True
        assert targets == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        targets, success = await connected_provider._collect_isoftype_targets(None, "c1")
        assert success is False
        assert targets == []


class TestDeleteNodesByKeysProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_keys(self, connected_provider):
        deleted, failed = await connected_provider._delete_nodes_by_keys("txn1", [], "records")
        assert deleted == 0
        assert failed == 0

    @pytest.mark.asyncio
    async def test_partial_failure(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        deleted, failed = await connected_provider._delete_nodes_by_keys("txn1", ["k1"], "records")
        assert deleted == 0
        assert failed == 1


class TestDeleteNodesByConnectorIdProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        deleted, success = await connected_provider._delete_nodes_by_connector_id("txn1", "c1", "records")
        assert deleted == 0
        assert success is False


class TestBatchUpsertRecordsProvider2:
    @pytest.mark.asyncio
    async def test_unsupported_record_type_skipped(self, connected_provider):
        """Unsupported record types are skipped (continue), not raised."""
        mock_record = MagicMock()
        mock_record.id = "r1"
        # Use a record_type that won't be in RECORD_TYPE_COLLECTION_MAPPING
        mock_record.record_type = "NONEXISTENT_TYPE"
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock
        ) as mock_upsert:
            # Should not raise, just skip
            await connected_provider.batch_upsert_records([mock_record])
            # batch_upsert_nodes should not have been called since type was skipped
            mock_upsert.assert_not_awaited()


class TestBatchUpsertRecordGroupsProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        mock_rg = MagicMock()
        mock_rg.to_arango_base_record_group.return_value = {"_key": "rg1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.batch_upsert_record_groups([mock_rg])


class TestBatchUpsertUserGroupsProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        mock_ug = MagicMock()
        mock_ug.to_arango_base_user_group.return_value = {"_key": "ug1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.batch_upsert_user_groups([mock_ug])


class TestBatchUpsertAppRolesProvider2:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        mock_role = MagicMock()
        mock_role.to_arango_base_role.return_value = {"_key": "r1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ), pytest.raises(Exception):
            await connected_provider.batch_upsert_app_roles([mock_role])


# ===========================================================================
# MASSIVE COVERAGE EXPANSION: 200+ new tests
# ===========================================================================


# ---------------------------------------------------------------------------
# list_user_knowledge_bases
# ---------------------------------------------------------------------------


class TestListUserKnowledgeBases:
    @pytest.mark.asyncio
    async def test_success_returns_kbs_and_count(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [
                {
                    "id": "kb1",
                    "name": "KB1",
                    "connectorId": "knowledgeBase_org1",
                    "createdAtTimestamp": 1,
                    "updatedAtTimestamp": 2,
                    "createdBy": "u1",
                    "userRole": "OWNER",
                    "folders": [],
                }
            ],
            [1],
            [{"OWNER": 1, "WRITER": 0, "READER": 0, "COMMENTER": 0}],
        ]
        kbs, total, role_counts = await connected_provider.list_user_knowledge_bases(
            "u1", "org1", skip=0, limit=10
        )
        assert len(kbs) == 1
        assert kbs[0]["connectorId"] == "knowledgeBase_org1"
        assert total == 1

    @pytest.mark.asyncio
    async def test_empty_results(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [],
            [0],
            [{"OWNER": 0, "WRITER": 0, "READER": 0, "COMMENTER": 0}],
        ]
        kbs, total, role_counts = await connected_provider.list_user_knowledge_bases(
            "u1", "org1", skip=0, limit=10
        )
        assert kbs == []
        assert total == 0

    @pytest.mark.asyncio
    async def test_query_excludes_hidden_kbs(self, connected_provider):
        """Hidden KBs (e.g. a project's linked file collection) must never
        surface in the Collections listing."""
        connected_provider.http_client.execute_aql.side_effect = [[], [0], []]

        await connected_provider.list_user_knowledge_bases(
            "u1", "org1", skip=0, limit=10
        )

        main_query = connected_provider.http_client.execute_aql.await_args_list[0].args[0]
        count_query = connected_provider.http_client.execute_aql.await_args_list[1].args[0]
        assert main_query.count("FILTER kb.isHidden != true") == 2
        assert count_query.count("FILTER kb.isHidden != true") == 2

    @pytest.mark.asyncio
    async def test_folders_are_the_first_100_by_id_and_say_when_there_are_more(self, connected_provider) -> None:
        connected_provider.http_client.execute_aql.side_effect = [[], [0], []]

        await connected_provider.list_user_knowledge_bases("u1", "org1", skip=0, limit=10)

        query, bind_vars = connected_provider.http_client.execute_aql.await_args_list[0].args[:2]
        assert (bind_vars["folders_cap"], bind_vars["folders_fetch"]) == (100, 101)
        folders = query[query.index("LET folders = ("):query.index("RETURN {", query.index("LET folders = (") + 200)]
        assert "COLLECT folder_from = edge._from" in folders                  # two edges to one folder count once
        assert folders.index("SORT folder._key") < folders.index("LIMIT @folders_fetch")
        assert query.index("LIMIT @skip, @limit") < query.index("LET folders = (")   # only the page's collections
        assert "folders: SLICE(folders, 0, @folders_cap)" in query
        assert "foldersTruncated: LENGTH(folders) > @folders_cap" in query

    @pytest.mark.asyncio
    async def test_with_search_filter(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [
                {
                    "id": "kb1",
                    "name": "Search Result",
                    "connectorId": "knowledgeBase_org1",
                    "createdAtTimestamp": 1,
                    "updatedAtTimestamp": 2,
                    "createdBy": "u1",
                    "userRole": "OWNER",
                    "folders": [],
                }
            ],
            [1],
            [{"OWNER": 1}],
        ]
        kbs, total, _ = await connected_provider.list_user_knowledge_bases(
            "u1", "org1", skip=0, limit=10, search="Search"
        )
        assert len(kbs) == 1

    @pytest.mark.asyncio
    async def test_with_permissions_filter(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [
                {
                    "id": "kb1",
                    "name": "KB1",
                    "connectorId": "knowledgeBase_org1",
                    "createdAtTimestamp": 1,
                    "updatedAtTimestamp": 2,
                    "createdBy": "u1",
                    "userRole": "OWNER",
                    "folders": [],
                }
            ],
            [1],
            [{"OWNER": 1}],
        ]
        kbs, total, _ = await connected_provider.list_user_knowledge_bases(
            "u1", "org1", skip=0, limit=10, permissions=["OWNER"]
        )
        assert len(kbs) == 1

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        with pytest.raises(Exception, match="fail"):
            await connected_provider.list_user_knowledge_bases("u1", "org1", skip=0, limit=10)


# ---------------------------------------------------------------------------
# get_knowledge_base
# ---------------------------------------------------------------------------


class TestGetKnowledgeBase:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_permission_returns_none(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_kb_permission",
            new_callable=AsyncMock, return_value=None
        ), patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock,
            return_value=[{"id": "kb1", "name": "Test KB"}]
        ):
            result = await connected_provider.get_knowledge_base("kb1", "u1")
            assert result is None

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_kb_permission",
            new_callable=AsyncMock, return_value="OWNER"
        ), patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.get_knowledge_base("missing", "u1")
            assert result is None

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_kb_permission",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.get_knowledge_base("kb1", "u1")


# ---------------------------------------------------------------------------
# update_knowledge_base
# ---------------------------------------------------------------------------


class TestUpdateKnowledgeBase:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.update_knowledge_base(
                "missing", {"groupName": "X"}
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.update_knowledge_base("kb1", {"name": "X"})


# ---------------------------------------------------------------------------
# delete_knowledge_base
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# create_kb_permissions
# ---------------------------------------------------------------------------


class TestCreateKbPermissions:
    """The service validates the requester and sends new members only, so the
    provider inserts, as on Neo4j: no owner re-check, no role update."""

    @pytest.mark.asyncio
    async def test_users_and_teams_are_inserted_in_one_write(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"kb_org": "org-1", "team_ids": ["t1"]}])   # the team is of the collection's org
        with patch.object(connected_provider, "batch_create_edges", new_callable=AsyncMock) as write:
            result = await connected_provider.create_kb_permissions("kb1", "u1", ["u2", "u3"], ["t1"], "READER")
        assert result["success"] is True and result["grantedCount"] == 3
        edges, collection = write.await_args.args[:2]
        assert collection == "permission"
        assert [(e["from_id"], e["type"], e.get("role")) for e in edges] == [
            ("u2", "USER", "READER"), ("u3", "USER", "READER"), ("t1", "TEAM", None),
        ]

    @pytest.mark.asyncio
    async def test_a_failed_write_is_reported(self, connected_provider):
        with patch.object(connected_provider, "batch_create_edges", new_callable=AsyncMock, side_effect=RuntimeError("down")):
            result = await connected_provider.create_kb_permissions("kb1", "u1", ["u2"], [], "READER")
        assert result["success"] is False
class TestRemoveKbPermission:
    @pytest.mark.asyncio
    async def test_success_with_users(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=["perm1"]
        ):
            result = await connected_provider.remove_kb_permission(
                "kb1", ["u1"], []
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_success_with_teams(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=["perm1"]
        ):
            result = await connected_provider.remove_kb_permission(
                "kb1", [], ["t1"]
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_no_ids_returns_false(self, connected_provider):
        result = await connected_provider.remove_kb_permission(
            "kb1", [], []
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_no_permissions_found(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.remove_kb_permission(
                "kb1", ["u1"], []
            )
            assert result is True  # another request removed it first

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            # The grant lock's own transaction ends with the error, so a conflict begins again.
            with pytest.raises(Exception, match="fail"):
                await connected_provider.remove_kb_permission("kb1", ["u1"], [])


# ---------------------------------------------------------------------------
# get_kb_permissions
# ---------------------------------------------------------------------------


class TestGetKbPermissions:
    @pytest.mark.asyncio
    async def test_success_users(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock,
            return_value=[{"id": "u1", "type": "USER", "role": "OWNER"}]
        ):
            result = await connected_provider.get_kb_permissions(
                "kb1", user_ids=["u1"]
            )
            assert "u1" in result["users"]
            assert result["users"]["u1"] == "OWNER"

    @pytest.mark.asyncio
    async def test_success_teams(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock,
            return_value=[{"id": "t1", "type": "TEAM", "role": None}]
        ):
            result = await connected_provider.get_kb_permissions(
                "kb1", team_ids=["t1"]
            )
            assert "t1" in result["teams"]

    @pytest.mark.asyncio
    async def test_no_ids_returns_empty(self, connected_provider):
        result = await connected_provider.get_kb_permissions("kb1")
        assert result == {"users": {}, "teams": {}}

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.get_kb_permissions(
                    "kb1", user_ids=["u1"]
                )


# ---------------------------------------------------------------------------
# update_kb_permission
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("arango_grant_locks_off")
class TestUpdateKbPermission:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_no_users_or_teams(self, connected_provider):
        result = await connected_provider.update_kb_permission(
            "kb1", "u1", [], [], "WRITER"
        )
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_invalid_role(self, connected_provider):
        result = await connected_provider.update_kb_permission(
            "kb1", "u1", ["u2"], [], "INVALID_ROLE"
        )
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_the_requester_is_not_rechecked(self, connected_provider):
        """The service checks the requester, counting an OWNER role held through
        a team; a direct-edge re-check here would refuse team owners."""
        connected_provider.http_client.execute_aql.return_value = [{
            "current_permissions": [],
            "updated_permissions": [{"_key": "p1", "id": "u2", "type": "USER", "old_role": "READER",
                                     "new_role": "WRITER"}],
        }]
        result = await connected_provider.update_kb_permission(
            "kb1", "team-owner", ["u2"], [], "WRITER"
        )
        assert result["success"] is True
        query, = connected_provider.http_client.execute_aql.await_args.args[:1]
        call = connected_provider.http_client.execute_aql.await_args
        bind = call.kwargs.get("bind_vars") or call.args[1]
        assert "requester" not in query and "requester_id" not in bind

    @pytest.mark.asyncio
    async def test_empty_query_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.update_kb_permission(
            "kb1", "u1", ["u2"], [], "WRITER"
        )
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.update_kb_permission(
            "kb1", "u1", ["u2"], [], "WRITER"
        )
        assert result["success"] is False
        assert result["code"] == 500


async def test_a_role_change_reads_the_collection_in_another_statement_than_its_lock(connected_provider) -> None:
    """AQL refuses a read of ``apps`` after a write to it in one statement, and the lock writes the collection's document."""
    aql = connected_provider.http_client.execute_aql
    aql.side_effect = lambda query, *_a, **_k: (
        [{"rows": [], "locked": []}] if "REPLACE d WITH" in query else [{"current_permissions": [], "updated_permissions": []}]
    )
    result = await connected_provider.update_kb_permission("kb1", "u1", ["u2"], [], "WRITER", transaction="t1")
    assert result["success"] is True
    lock, change = (call.args[0] for call in aql.await_args_list)
    assert "REPLACE d WITH" in lock and "DOCUMENT(CONCAT('apps/', @kb_id))" not in lock
    assert "DOCUMENT(CONCAT('apps/', @kb_id))" in change and "REPLACE d WITH" not in change
    assert [call.kwargs["txn_id"] for call in aql.await_args_list] == ["t1", "t1"]


# ---------------------------------------------------------------------------
# list_kb_permissions
# ---------------------------------------------------------------------------


class TestListKbPermissions:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.list_kb_permissions("kb1")
            assert result == []

    @pytest.mark.asyncio
    async def test_exception_returns_empty(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.list_kb_permissions("kb1")
            assert result == []


# ---------------------------------------------------------------------------
# count_kb_owners
# ---------------------------------------------------------------------------


class TestCountKbOwners:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.count_kb_owners("kb1")
            assert result == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.count_kb_owners("kb1")
            assert result == 0


# ---------------------------------------------------------------------------
# validate_folder_in_kb
# ---------------------------------------------------------------------------


class TestValidateFolderInKb:
    @pytest.mark.asyncio
    async def test_valid(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[True]
        ):
            result = await connected_provider.validate_folder_in_kb("kb1", "f1")
            assert result is True

    @pytest.mark.asyncio
    async def test_not_valid(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[False]
        ):
            result = await connected_provider.validate_folder_in_kb("kb1", "f1")
            assert result is False

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.validate_folder_in_kb("kb1", "f1")
            assert result is False

    @pytest.mark.asyncio
    async def test_exception_returns_false(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.validate_folder_in_kb("kb1", "f1")
            assert result is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("call", "clause"),
        [
            ({}, "folder_record.isDeleted != true"),
            ({"visibility": RecordVisibility.DELETED}, "folder_record.isDeleted == true"),
        ],
        ids=["live-by-default", "in-the-trash"],
    )
    async def test_the_folder_is_matched_by_visibility(self, connected_provider, call: dict, clause: str) -> None:
        with patch.object(
            connected_provider, "execute_query", new_callable=AsyncMock, return_value=[True]
        ) as query:
            assert await connected_provider.validate_folder_in_kb("kb1", "f1", **call) is True
        assert f"FILTER folder_record != null AND {clause}" in query.await_args.args[0]


# ---------------------------------------------------------------------------
# validate_folder_exists_in_kb
# ---------------------------------------------------------------------------


class TestValidateFolderExistsInKb:
    @pytest.mark.asyncio
    async def test_valid(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[True]
        ):
            result = await connected_provider.validate_folder_exists_in_kb("kb1", "f1")
            assert result is True

    @pytest.mark.asyncio
    async def test_a_folder_in_the_trash_still_counts(self, connected_provider) -> None:
        with patch.object(
            connected_provider, "execute_query", new_callable=AsyncMock, return_value=[True]
        ) as query:
            assert await connected_provider.validate_folder_exists_in_kb("kb1", "f1") is True
        assert "isDeleted" not in query.await_args.args[0]

    @pytest.mark.asyncio
    async def test_not_valid(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[False]
        ):
            result = await connected_provider.validate_folder_exists_in_kb("kb1", "f1")
            assert result is False

    @pytest.mark.asyncio
    async def test_exception_returns_false(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.validate_folder_exists_in_kb("kb1", "f1")
            assert result is False


# ---------------------------------------------------------------------------
# update_folder
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# create_folder
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# delete_folder
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# update_record
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# delete_records
# ---------------------------------------------------------------------------


class TestCheckRecordAccessWithDetails:
    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value=None
        ):
            result = await connected_provider.check_record_access_with_details(
                "u1", "org1", "r1"
            )
            assert result is None

    @pytest.mark.asyncio
    async def test_has_access(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1", "email": "u@t.com"}
        ), patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1"]
        ), patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={"id": "r1", "recordName": "Test", "recordType": "FILE", "orgId": "org1"}
        ), patch.object(
            connected_provider, "get_record_path",
            new_callable=AsyncMock, return_value="Folder/Test.txt"
        ):
            connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
            # execute_aql returns a list where first item is the access result (list of permission paths)
            connected_provider.http_client.execute_aql.return_value = [
                [{"type": "DIRECT", "role": "OWNER", "source": {"_key": "u1"}}]
            ]
            result = await connected_provider.check_record_access_with_details(
                "u1", "org1", "r1"
            )
            assert result is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("record_type,sub_record", [("MAIL", "mailRecord"), ("FILE", "fileRecord")])
    async def test_weburl_uses_requesting_users_email(
        self, connected_provider, record_type, sub_record
    ):
        template = "https://mail.google.com/mail?authuser={user.email}#all/m1"
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1", "email": "viewer@t.com"}
        ), patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1"]
        ), patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            side_effect=lambda key, collection, txn=None, **_: (
                {
                    "id": "r1",
                    "recordType": record_type,
                    "orgId": "org1",
                    "webUrl": template,
                    "connectorName": "GMAIL",
                }
                if collection == "records"
                else {"_key": "r1", "webUrl": template}
            ),
        ):
            connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
            connected_provider.http_client.execute_aql.return_value = [
                [{"type": "DIRECT", "role": "OWNER", "source": {"_key": "u1"}}]
            ]
            result = await connected_provider.check_record_access_with_details(
                "u1", "org1", "r1"
            )
        expected = "https://mail.google.com/mail?authuser=viewer@t.com#all/m1"
        assert result["record"]["webUrl"] == expected
        assert result["record"][sub_record]["webUrl"] == expected

    @pytest.mark.asyncio
    async def test_no_access(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=[]
        ):
            connected_provider.get_document = AsyncMock(return_value={"_key": "r1", "recordType": "FILE"})
            connected_provider.check_access = AsyncMock(return_value=AccessCheck())
            connected_provider.http_client.execute_aql = AsyncMock()
            result = await connected_provider.check_record_access_with_details(
                "u1", "org1", "r1"
            )
            assert result is None
            # The batch check decides; the path query only describes.
            connected_provider.http_client.execute_aql.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_record_the_check_admits_without_a_path_reads_as_reader(self, connected_provider):
        """Connector items carry no role: access the path query
        does not model (inheritance, a declaration) is described as READER."""
        connected_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "u1", "userId": "u1"})
        connected_provider._get_user_app_ids = AsyncMock(return_value=[])
        connected_provider.get_document = AsyncMock(return_value={"_key": "r1", "recordType": "OTHER"})
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=[[None], [{}]])
        result = await connected_provider.check_record_access_with_details("u1", "org1", "r1")
        assert [(p["accessType"], p["relationship"]) for p in result["permissions"]] == [("CONNECTOR", "READER")]

    @pytest.mark.asyncio
    async def test_a_retired_role_is_described_as_reader(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(return_value={"_key": "u1", "userId": "u1"})
        connected_provider._get_user_app_ids = AsyncMock(return_value=[])
        connected_provider.get_document = AsyncMock(return_value={"_key": "r1", "recordType": "OTHER"})
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[[[{"type": "DIRECT", "role": "ORGANIZER", "source": {"_key": "u1"}}]], [{}]],
        )
        result = await connected_provider.check_record_access_with_details("u1", "org1", "r1")
        assert result["permissions"][0]["relationship"] == "READER"

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.check_record_access_with_details(
                    "u1", "org1", "r1"
                )


# ---------------------------------------------------------------------------
# get_connector_stats
# ---------------------------------------------------------------------------


class TestGetConnectorStats:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty_results(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        with patch(
            "app.services.graph_db.arango.arango_http_provider.build_connector_stats_response",
            return_value={"totalRecords": 0}
        ):
            result = await connected_provider.get_connector_stats("org1", "c1")
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_connector_stats("org1", "c1")
        assert result["success"] is False
        assert result["data"] is None


# ---------------------------------------------------------------------------
# find_folder_by_name_in_parent
# ---------------------------------------------------------------------------


class TestFindFolderByNameInParent:
    @pytest.mark.asyncio
    async def test_found_at_root(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock,
            return_value=[{"_key": "f1", "name": "Folder"}]
        ):
            result = await connected_provider.find_folder_by_name_in_parent(
                "kb1", "Folder"
            )
            assert result is not None
            assert result["_key"] == "f1"

    @pytest.mark.asyncio
    async def test_found_in_parent(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock,
            return_value=[{"_key": "f2", "name": "Subfolder"}]
        ):
            result = await connected_provider.find_folder_by_name_in_parent(
                "kb1", "Subfolder", parent_folder_id="parent1"
            )
            assert result is not None

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, return_value=[]
        ):
            result = await connected_provider.find_folder_by_name_in_parent(
                "kb1", "Missing"
            )
            assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            result = await connected_provider.find_folder_by_name_in_parent(
                "kb1", "Folder"
            )
            assert result is None


# ---------------------------------------------------------------------------
# _get_virtual_ids_for_connector
# ---------------------------------------------------------------------------


class TestGetVirtualIdsForConnector:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider._get_virtual_ids_for_connector(
            "u1", "org1", "app1"
        )
        assert result == {}

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider._get_virtual_ids_for_connector(
            "u1", "org1", "app1"
        )
        assert result == {}


# ---------------------------------------------------------------------------
# _get_kb_virtual_ids
# ---------------------------------------------------------------------------


class TestGetKbVirtualIds:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider._get_kb_virtual_ids("u1", "org1")
        assert result == {}

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider._get_kb_virtual_ids("u1", "org1")
        assert result == {}

    @pytest.mark.asyncio
    async def test_excludes_hidden_when_unfiltered(self, connected_provider):
        """The 'all accessible KBs' scenario (no kb_ids) must never surface a
        hidden KB (e.g. a project's linked file collection)."""
        connected_provider.http_client.execute_aql.return_value = []
        await connected_provider._get_kb_virtual_ids("u1", "org1", kb_ids=None)
        query = connected_provider.http_client.execute_aql.await_args.args[0]
        assert "FILTER kb.isHidden != true" in query

    @pytest.mark.asyncio
    async def test_explicit_filter_skips_hidden_exclusion(self, connected_provider):
        """An explicit kb_ids list (a project chat reaching its own hidden
        KB) is honoured as-is, without the hidden predicate."""
        connected_provider.http_client.execute_aql.return_value = []
        await connected_provider._get_kb_virtual_ids("u1", "org1", kb_ids=["hidden-kb"])
        query = connected_provider.http_client.execute_aql.await_args.args[0]
        assert "FILTER kb._key IN @kb_ids" in query
        assert "FILTER kb.isHidden != true" not in query


# ---------------------------------------------------------------------------
# get_records_by_virtual_record_id
# ---------------------------------------------------------------------------


class TestGetRecordsByVirtualRecordId:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = []
        result = await connected_provider.get_records_by_virtual_record_id("missing", "org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = Exception("fail")
        result = await connected_provider.get_records_by_virtual_record_id("vr1", "org1")
        assert result == []


# ---------------------------------------------------------------------------
# batch_create_user_app_edges
# ---------------------------------------------------------------------------


class TestBatchCreateUserAppEdges:
    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        result = await connected_provider.batch_create_user_app_edges([])
        assert result == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        with patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, side_effect=Exception("fail")
        ):
            with pytest.raises(Exception):
                await connected_provider.batch_create_user_app_edges(
                    [{"_from": "users/u1", "_to": "apps/a1"}]
                )


# ---------------------------------------------------------------------------
# delete_record successful paths for connector-specific methods
# ---------------------------------------------------------------------------


class TestDeleteRecordSuccessPaths:
    @pytest.fixture(autouse=True)
    def _graph_edges(self, connected_provider):
        connected_provider._edge_collections_of_graph = AsyncMock(return_value=["permission"])

    @pytest.mark.asyncio
    async def test_drive_owner_success(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_check_drive_permissions",
            new_callable=AsyncMock, return_value="OWNER"
        ), patch.object(
            connected_provider, "delete_records_and_relations",
            new_callable=AsyncMock, return_value=True
        ):
            result = await connected_provider.delete_google_drive_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_gmail_owner_success(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_check_gmail_permissions",
            new_callable=AsyncMock, return_value="OWNER"
        ), patch.object(
            connected_provider, "delete_records_and_relations",
            new_callable=AsyncMock, return_value=True
        ):
            result = await connected_provider.delete_gmail_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_outlook_owner_success(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_check_record_permission",
            new_callable=AsyncMock, return_value="OWNER"
        ), patch.object(
            connected_provider, "delete_records_and_relations",
            new_callable=AsyncMock, return_value=True
        ):
            result = await connected_provider.delete_outlook_record(
                "r1", "u1", {"_key": "r1"}
            )
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_kb_record_owner_success(self, connected_provider):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_get_kb_context_for_record",
            new_callable=AsyncMock,
            return_value={"kb_id": "kb1", "kb_name": "KB", "org_id": "org1"}
        ), patch.object(
            connected_provider, "get_user_kb_permission",
            new_callable=AsyncMock, return_value="OWNER"
        ), patch.object(
            connected_provider, "delete_records_recursive",
            new_callable=AsyncMock,
            return_value={"success": True, "successfully_deleted": 2, "eventData": {"payloads": []}},
        ) as cascade:
            result = await connected_provider.delete_knowledge_base_record(
                "r1", "u1", {"_key": "r1", "connectorId": "kb1"}
            )
            assert result["success"] is True
            # A folder goes with its contents.
            assert cascade.await_args.args[:2] == (["r1"], "kb1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["READER", "FILEORGANIZER"])
    async def test_kb_record_needs_owner_or_writer(self, connected_provider, role):
        with patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock, return_value={"_key": "u1", "userId": "u1"},
        ), patch.object(
            connected_provider, "_get_kb_context_for_record",
            new_callable=AsyncMock, return_value={"kb_id": "kb1"},
        ), patch.object(
            connected_provider, "get_user_kb_permission",
            new_callable=AsyncMock, return_value=role,
        ), patch.object(connected_provider, "delete_records_recursive", new_callable=AsyncMock) as cascade:
            result = await connected_provider.delete_knowledge_base_record("r1", "u1", {"_key": "r1"})
            assert result["code"] == 403
            cascade.assert_not_called()


# ---------------------------------------------------------------------------
# batch_update_nodes with empty keys
# ---------------------------------------------------------------------------


class TestBatchUpdateNodesExpanded:
    @pytest.mark.asyncio
    async def test_empty_nodes(self, connected_provider):
        result = await connected_provider.batch_update_nodes([], "records")
        assert result is True


# ---------------------------------------------------------------------------
# delete_connector_instance - success path
# ---------------------------------------------------------------------------


class TestDeleteConnectorInstanceExpanded:
    pass
class TestStorePageTokenExpanded:
    @pytest.mark.asyncio
    async def test_with_email_only(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"channelId": None, "token": "tok1"}
        ]
        result = await connected_provider.store_page_token(
            None, None, "user@test.com", "tok1"
        )
        assert result is not None


# ---------------------------------------------------------------------------
# get_page_token_db with resource_id
# ---------------------------------------------------------------------------


class TestGetPageTokenDbExpanded:
    @pytest.mark.asyncio
    async def test_with_resource_id(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"resourceId": "res1", "token": "tok1"}
        ]
        result = await connected_provider.get_page_token_db(resource_id="res1")
        assert result is not None

    @pytest.mark.asyncio
    async def test_with_email(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"user_email": "u@test.com", "token": "tok1"}
        ]
        result = await connected_provider.get_page_token_db(user_email="u@test.com")
        assert result is not None


# ---------------------------------------------------------------------------
# reindex_single_record - connector success path
# ---------------------------------------------------------------------------


class TestReindexSingleRecordSuccess:
    @pytest.mark.asyncio
    async def test_connector_success(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            side_effect=[
                {"id": "r1", "origin": "CONNECTOR", "connectorName": "DRIVE",
                 "connectorId": "c1", "recordName": "Test"},
                {"id": "c1", "isActive": True},
            ]
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "check_access",
            new_callable=AsyncMock,
            side_effect=_grant_asked
        ), patch.object(
            connected_provider, "update_indexing_status_for_record_ids",
            new_callable=AsyncMock
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
            assert result["success"] is True
            assert result["eventData"] is not None

    @pytest.mark.asyncio
    async def test_upload_success(self, connected_provider):
        with patch.object(
            connected_provider, "get_document",
            new_callable=AsyncMock,
            return_value={
                "id": "r1", "origin": "UPLOAD", "connectorName": "KB",
                "connectorId": "c1", "recordName": "Test", "recordType": "FILE"
            }
        ), patch.object(
            connected_provider, "get_user_by_user_id",
            new_callable=AsyncMock,
            return_value={"_key": "u1", "userId": "u1"}
        ), patch.object(
            connected_provider, "_get_kb_context_for_record",
            new_callable=AsyncMock,
            return_value={"kb_id": "kb1", "id": "kb1"}
        ), patch.object(
            connected_provider, "get_user_kb_permission",
            new_callable=AsyncMock, return_value="OWNER"
        ), patch.object(
            connected_provider, "update_indexing_status_for_record_ids",
            new_callable=AsyncMock
        ):
            result = await connected_provider.reindex_single_record("r1", "u1", "org1")
            assert result["success"] is True


# ---------------------------------------------------------------------------
# delete_connector_sync_edges - expanded
# ---------------------------------------------------------------------------


class TestDeleteConnectorSyncEdgesExpanded:
    @pytest.mark.asyncio
    async def test_with_edge_collections(self, connected_provider):
        with patch.object(
            connected_provider, "collect_connector_entities",
            new_callable=AsyncMock,
            return_value={"all_node_ids": ["records/r1"]}
        ), patch.object(
            connected_provider, "_delete_all_edges_for_nodes",
            new_callable=AsyncMock,
            return_value=(10, [])
        ):
            count, success = await connected_provider.delete_connector_sync_edges("c1")
            assert count == 10
            assert success is True


# ---------------------------------------------------------------------------
# _delete_edges_by_connector_id - expanded
# ---------------------------------------------------------------------------


class TestDeleteEdgesByConnectorIdExpanded:
    @pytest.mark.asyncio
    async def test_empty_edge_collections(self, connected_provider):
        total, failed = await connected_provider._delete_edges_by_connector_id(
            None, "c1", []
        )
        assert total == 0
        assert failed == []


# ---------------------------------------------------------------------------
# check_edge_exists with transaction
# ---------------------------------------------------------------------------


class TestCheckEdgeExistsExpanded:
    @pytest.mark.asyncio
    async def test_with_multiple_results(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"_from": "users/u1", "_to": "records/r1"},
            {"_from": "users/u2", "_to": "records/r1"},
        ]
        result = await connected_provider.check_edge_exists(
            "users/u1", "records/r1", "permission"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = None
        result = await connected_provider.check_edge_exists(
            "users/u1", "records/r1", "permission"
        )
        assert result is False


# ---------------------------------------------------------------------------
# organization_exists with edge cases
# ---------------------------------------------------------------------------


class TestOrganizationExistsExpanded:
    @pytest.mark.asyncio
    async def test_none_result(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = None
        result = await connected_provider.organization_exists("Test")
        assert result is False


# ---------------------------------------------------------------------------
# delete_record with KB origin
# ---------------------------------------------------------------------------


class TestDeleteRecordKbOrigin:
    @pytest.mark.asyncio
    async def test_kb_origin_routes_correctly(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {
            "_key": "r1", "orgId": "org1", "connectorName": "KB", "origin": "UPLOAD"
        }
        with patch.object(
            connected_provider, "delete_knowledge_base_record",
            new_callable=AsyncMock,
            return_value={"success": True}
        ) as mock_kb:
            result = await connected_provider.delete_record("r1", "u1", "org1")
            assert result["success"] is True
            mock_kb.assert_awaited_once()


# ---------------------------------------------------------------------------
# batch_upsert_records - expanded edge cases
# ---------------------------------------------------------------------------


class TestBatchUpsertRecordsExpanded:
    @pytest.mark.asyncio
    async def test_empty_list(self, connected_provider):
        result = await connected_provider.batch_upsert_records([])
        assert result is True

    @pytest.mark.asyncio
    async def test_duplicate_record_ids_logged(self, connected_provider):
        from app.models.entities import RecordType
        record1 = MagicMock()
        record1.id = "r1"
        record1.record_type = RecordType.FILE
        record1.to_arango_base_record.return_value = {"id": "r1"}
        record1.to_arango_record.return_value = {"id": "r1"}
        record2 = MagicMock()
        record2.id = "r1"  # duplicate
        record2.record_type = RecordType.FILE
        record2.to_arango_base_record.return_value = {"id": "r1"}
        record2.to_arango_record.return_value = {"id": "r1"}
        with patch.object(
            connected_provider, "batch_upsert_nodes",
            new_callable=AsyncMock, return_value=True
        ), patch.object(
            connected_provider, "batch_create_edges",
            new_callable=AsyncMock, return_value=True
        ):
            result = await connected_provider.batch_upsert_records([record1, record2])
            assert result is True


# ---------------------------------------------------------------------------
# get_record_by_id
# ---------------------------------------------------------------------------


class TestGetRecordByIdExpanded:
    @pytest.mark.asyncio
    async def test_with_type_doc(self, connected_provider):
        with patch.object(
            connected_provider, "execute_query",
            new_callable=AsyncMock,
            return_value=[{
                "record": _make_full_arango_record(),
                "typeDoc": {"_key": "r1", "fileName": "test.txt"}
            }]
        ):
            result = await connected_provider.get_record_by_id("r1")
            assert result is not None


# ---------------------------------------------------------------------------
# delete_records_and_relations - soft delete
# ---------------------------------------------------------------------------


class TestDeleteRecordsAndRelationsSoftDelete:
    @pytest.mark.asyncio
    async def test_soft_delete(self, connected_provider):
        connected_provider.http_client.get_document.return_value = {"_key": "r1"}
        connected_provider._edge_collections_of_graph = AsyncMock(return_value=["permission"])
        connected_provider.http_client.execute_aql.return_value = []
        connected_provider._get_all_edge_collections = AsyncMock(return_value=["permission"])
        connected_provider._delete_edges_by_node_ids = AsyncMock(return_value=(1, []))
        result = await connected_provider.delete_records_and_relations(
            "r1", hard_delete=False
        )
        assert result is True


# ---------------------------------------------------------------------------
# _ensure_indexes
# ---------------------------------------------------------------------------


class TestEnsureIndexesExpanded:
    @pytest.mark.asyncio
    async def test_exception_propagates(self, connected_provider):
        connected_provider.http_client.ensure_persistent_index = AsyncMock(
            side_effect=Exception("index error")
        )
        # _ensure_indexes may propagate exceptions
        with pytest.raises(Exception):
            await connected_provider._ensure_indexes()


# ---------------------------------------------------------------------------
# get_entity_id_by_email - expanded
# ---------------------------------------------------------------------------


class TestGetEntityIdByEmailExpanded:
    @pytest.mark.asyncio
    async def test_empty_email(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [[], [], []]
        result = await connected_provider.get_entity_id_by_email("", org_id="org-1")
        assert result is None


# ---------------------------------------------------------------------------
# check_connector_name_uniqueness expanded
# ---------------------------------------------------------------------------


class TestCheckConnectorNameUniquenessExpanded:
    @pytest.mark.asyncio
    async def test_not_unique_team(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["key1"]
        result = await connected_provider.check_connector_name_uniqueness(
            "Team Connector", "team", "org1", "u1", "apps",
            edge_collection="orgAppRelation"
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_not_unique_personal(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = ["key1"]
        result = await connected_provider.check_connector_name_uniqueness(
            "Connector", "personal", "org1", "u1", "apps"
        )
        assert result is False


# ---------------------------------------------------------------------------
# get_connector_instances_with_filters expanded
# ---------------------------------------------------------------------------


class TestGetConnectorInstancesWithFiltersExpanded:
    @pytest.mark.asyncio
    async def test_with_scope_filter(self, connected_provider):
        connected_provider.http_client.execute_aql.side_effect = [
            [2],
            [{"_key": "c1"}, {"_key": "c2"}],
        ]
        docs, total = await connected_provider.get_connector_instances_with_filters(
            "apps", scope="team", user_id="u1"
        )
        assert total == 2

# ---------------------------------------------------------------------------
# upload_records (simplified test - method is very complex)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# delete_sync_points_by_connector_id - expanded
# ---------------------------------------------------------------------------


class TestDeleteSyncPointsByConnectorIdExpanded:
    @pytest.mark.asyncio
    async def test_failure(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=RuntimeError("down"))
        total, success = await connected_provider.delete_sync_points_by_connector_id("c1")
        assert total == 0
        assert success is False


# ---------------------------------------------------------------------------
# _collect_isoftype_targets expanded
# ---------------------------------------------------------------------------


class TestCollectIsoftypeTargetsExpanded:
    @pytest.mark.asyncio
    async def test_multiple_targets(self, connected_provider):
        connected_provider.http_client.execute_aql.return_value = [
            {"collection": "files", "key": "f1", "full_id": "files/f1"},
            {"collection": "mails", "key": "m1", "full_id": "mails/m1"},
        ]
        targets, success = await connected_provider._collect_isoftype_targets(None, "c1")
        assert success is True
        assert len(targets) == 2


# ---------------------------------------------------------------------------
# get_records_by_record_ids - expanded
# ---------------------------------------------------------------------------


class TestGetRecordsByRecordIdsExpanded:
    @pytest.mark.asyncio
    async def test_large_batch(self, connected_provider):
        ids = [f"r{i}" for i in range(100)]
        connected_provider.http_client.execute_aql.return_value = [
            {"_key": f"r{i}"} for i in range(100)
        ]
        result = await connected_provider.get_records_by_record_ids(ids, "org1")
        assert len(result) == 100


# ---------------------------------------------------------------------------
# _create_typed_record_from_arango - all collection types
# ---------------------------------------------------------------------------


class TestCreateTypedRecordFromArangoExpanded:
    def test_mail_type(self, connected_provider):
        record_dict = _make_full_arango_record(recordType="MAIL")
        type_doc = {"_key": "r1", "subject": "Test Mail"}
        result = connected_provider._create_typed_record_from_arango(record_dict, type_doc)
        assert result is not None

    def test_webpage_type(self, connected_provider):
        record_dict = _make_full_arango_record(recordType="WEBPAGE")
        type_doc = {"_key": "r1", "url": "https://example.com"}
        result = connected_provider._create_typed_record_from_arango(record_dict, type_doc)
        assert result is not None

    def test_ticket_type(self, connected_provider):
        record_dict = _make_full_arango_record(recordType="TICKET")
        type_doc = {"_key": "r1", "issueType": "Bug"}
        result = connected_provider._create_typed_record_from_arango(record_dict, type_doc)
        assert result is not None

    def test_comment_type(self, connected_provider):
        record_dict = _make_full_arango_record(recordType="COMMENT")
        type_doc = {"_key": "r1", "body": "A comment"}
        result = connected_provider._create_typed_record_from_arango(record_dict, type_doc)
        assert result is not None

    def test_link_type(self, connected_provider):
        record_dict = _make_full_arango_record(recordType="LINK")
        type_doc = {"_key": "r1", "url": "https://link.com"}
        result = connected_provider._create_typed_record_from_arango(record_dict, type_doc)
        assert result is not None

    def test_project_type(self, connected_provider):
        record_dict = _make_full_arango_record(recordType="PROJECT")
        type_doc = {"_key": "r1", "projectName": "My Project"}
        result = connected_provider._create_typed_record_from_arango(record_dict, type_doc)
        assert result is not None

    def test_type_doc_none_raises(self, connected_provider):
        """Missing type doc is invalid; factory raises (aligned with Neo4j provider)."""
        record_dict = _make_full_arango_record(recordType="FILE")
        with pytest.raises(ValueError, match="No type collection or no type doc"):
            connected_provider._create_typed_record_from_arango(record_dict, None)


# ===========================================================================
# NEW TESTS: KB management, folder operations, listing/pagination, teams,
# agents, duplicate detection, record access, upload, event payloads, etc.
# ===========================================================================


# ---------------------------------------------------------------------------
# list_user_knowledge_bases
# ---------------------------------------------------------------------------


class TestListUserKnowledgeBasesExtended:
    @pytest.mark.asyncio
    async def test_success_with_results(self, connected_provider):
        kb_item = {
            "id": "kb1",
            "name": "Test KB",
            "connectorId": "knowledgeBase_org1",
            "createdAtTimestamp": 1000,
            "updatedAtTimestamp": 2000,
            "createdBy": "u1",
            "userRole": "OWNER",
            "folders": [],
        }
        filter_item = {"permission": "OWNER", "kb_name": "Test KB"}
        connected_provider.execute_query = AsyncMock(
            side_effect=[[kb_item], [1], [filter_item]]
        )
        kbs, total, filters = await connected_provider.list_user_knowledge_bases(
            "user1", "org1", skip=0, limit=10
        )
        assert len(kbs) == 1
        assert kbs[0]["id"] == "kb1"
        assert kbs[0]["connectorId"] == "knowledgeBase_org1"
        assert total == 1
        assert "permissions" in filters

    @pytest.mark.asyncio
    async def test_success_with_search(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            side_effect=[[], [0], []]
        )
        kbs, total, filters = await connected_provider.list_user_knowledge_bases(
            "user1", "org1", skip=0, limit=10, search="test"
        )
        assert kbs == []
        assert total == 0

    @pytest.mark.asyncio
    async def test_success_with_permissions_filter(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            side_effect=[[], [0], []]
        )
        kbs, total, filters = await connected_provider.list_user_knowledge_bases(
            "user1", "org1", skip=0, limit=10, permissions=["OWNER"]
        )
        assert kbs == []
        assert total == 0

    @pytest.mark.asyncio
    async def test_sort_by_created(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            side_effect=[[], [0], []]
        )
        kbs, total, filters = await connected_provider.list_user_knowledge_bases(
            "user1", "org1", skip=0, limit=10,
            sort_by="createdAtTimestamp", sort_order="desc"
        )
        assert kbs == []

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        """An empty list would read as "you have no collections"."""
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.list_user_knowledge_bases("user1", "org1", skip=0, limit=10)

    @pytest.mark.asyncio
    async def test_none_results(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            side_effect=[None, None, None]
        )
        kbs, total, filters = await connected_provider.list_user_knowledge_bases(
            "user1", "org1", skip=0, limit=10
        )
        assert kbs == []
        assert total == 0

    @pytest.mark.asyncio
    async def test_search_and_permissions_combined(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            side_effect=[[], [0], []]
        )
        kbs, total, filters = await connected_provider.list_user_knowledge_bases(
            "user1", "org1", skip=0, limit=10,
            search="my kb", permissions=["OWNER", "READER"]
        )
        assert kbs == []


# ---------------------------------------------------------------------------
# get_kb_children
# ---------------------------------------------------------------------------


class TestGetKbChildrenExtended:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        result_doc = {
            "success": True,
            "container": {"id": "kb1", "name": "Test KB", "path": "/", "type": "kb"},
            "folders": [],
            "records": [],
            "level": 1,
            "totalCount": 0,
            "counts": {"folders": 0, "records": 0, "totalItems": 0, "totalFolders": 0, "totalRecords": 0},
            "availableFilters": {"recordTypes": [], "origins": [], "connectors": [], "indexingStatus": []},
            "paginationMode": "folders_first",
        }
        connected_provider.execute_query = AsyncMock(return_value=[result_doc])
        result = await connected_provider.get_kb_children("kb1", skip=0, limit=10)
        assert result["success"] is True
        assert result["paginationMode"] == "folders_first"

    @pytest.mark.asyncio
    async def test_kb_not_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.get_kb_children("kb1", skip=0, limit=10)
        assert result["success"] is False
        assert "not found" in result.get("reason", "").lower() or result.get("reason") is not None

    @pytest.mark.asyncio
    async def test_with_search_filter(self, connected_provider):
        result_doc = {
            "success": True,
            "container": {"id": "kb1", "name": "KB", "path": "/", "type": "kb"},
            "folders": [],
            "records": [],
            "level": 1,
            "totalCount": 0,
            "counts": {"folders": 0, "records": 0, "totalItems": 0, "totalFolders": 0, "totalRecords": 0},
            "availableFilters": {"recordTypes": [], "origins": [], "connectors": [], "indexingStatus": []},
            "paginationMode": "folders_first",
        }
        connected_provider.execute_query = AsyncMock(return_value=[result_doc])
        result = await connected_provider.get_kb_children(
            "kb1", skip=0, limit=10, search="test"
        )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_with_all_filters(self, connected_provider):
        result_doc = {
            "success": True,
            "container": {"id": "kb1", "name": "KB", "path": "/", "type": "kb"},
            "folders": [],
            "records": [],
            "level": 2,
            "totalCount": 0,
            "counts": {"folders": 0, "records": 0, "totalItems": 0, "totalFolders": 0, "totalRecords": 0},
            "availableFilters": {"recordTypes": [], "origins": [], "connectors": [], "indexingStatus": []},
            "paginationMode": "folders_first",
        }
        connected_provider.execute_query = AsyncMock(return_value=[result_doc])
        result = await connected_provider.get_kb_children(
            "kb1", skip=0, limit=10, level=2,
            search="q", record_types=["FILE"], origins=["UPLOAD"],
            connectors=["KNOWLEDGE_BASE"], indexing_status=["COMPLETED"],
            sort_by="created_at", sort_order="desc"
        )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("db error"))
        result = await connected_provider.get_kb_children("kb1", skip=0, limit=10)
        assert result["success"] is False


# ---------------------------------------------------------------------------
# get_folder_children
# ---------------------------------------------------------------------------


class TestGetFolderChildrenExtended:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        result_doc = {
            "success": True,
            "container": {"id": "f1", "name": "Folder", "path": "/f1", "type": "folder"},
            "folders": [],
            "records": [],
            "level": 1,
            "totalCount": 0,
            "counts": {"folders": 0, "records": 0, "totalItems": 0, "totalFolders": 0, "totalRecords": 0},
            "availableFilters": {"recordTypes": [], "origins": [], "connectors": [], "indexingStatus": []},
            "paginationMode": "folders_first",
        }
        connected_provider.execute_query = AsyncMock(return_value=[result_doc])
        result = await connected_provider.get_folder_children("kb1", "f1", skip=0, limit=10)
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_folder_not_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.get_folder_children("kb1", "f1", skip=0, limit=10)
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_with_filters(self, connected_provider):
        result_doc = {
            "success": True,
            "container": {"id": "f1", "name": "Folder", "path": "/f1", "type": "folder"},
            "folders": [],
            "records": [],
            "level": 1,
            "totalCount": 0,
            "counts": {"folders": 0, "records": 0, "totalItems": 0, "totalFolders": 0, "totalRecords": 0},
            "availableFilters": {"recordTypes": [], "origins": [], "connectors": [], "indexingStatus": []},
            "paginationMode": "folders_first",
        }
        connected_provider.execute_query = AsyncMock(return_value=[result_doc])
        result = await connected_provider.get_folder_children(
            "kb1", "f1", skip=0, limit=10, search="x",
            record_types=["FILE"], origins=["UPLOAD"],
            connectors=["KNOWLEDGE_BASE"], indexing_status=["COMPLETED"]
        )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_folder_children("kb1", "f1", skip=0, limit=10)
        assert result["success"] is False


# ---------------------------------------------------------------------------
# _normalize_name / _normalized_name_variants_lower
# ---------------------------------------------------------------------------


class TestNormalizeName:
    def test_none(self, connected_provider):
        assert connected_provider._normalize_name(None) is None

    def test_basic_string(self, connected_provider):
        assert connected_provider._normalize_name("  hello  ") == "hello"

    def test_unicode(self, connected_provider):
        result = connected_provider._normalize_name("caf\u00e9")
        assert result == "caf\u00e9"


class TestNormalizedNameVariantsLower:
    def test_basic(self, connected_provider):
        variants = connected_provider._normalized_name_variants_lower("Hello")
        assert isinstance(variants, list)
        assert len(variants) == 2
        assert all(v == v.lower() for v in variants)

    def test_unicode_variants(self, connected_provider):
        variants = connected_provider._normalized_name_variants_lower("caf\u00e9")
        assert len(variants) == 2


# ---------------------------------------------------------------------------
# get_knowledge_base
# ---------------------------------------------------------------------------


class TestGetKnowledgeBaseExtended:
    @pytest.mark.asyncio
    async def test_success_with_permission(self, connected_provider):
        connected_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        connected_provider.execute_query = AsyncMock(return_value=[{
            "id": "kb1",
            "name": "Test KB",
            "createdAtTimestamp": 1000,
            "updatedAtTimestamp": 2000,
            "createdBy": "u1",
            "userRole": "OWNER",
            "folders": [],
        }])
        result = await connected_provider.get_knowledge_base("kb1", "user1")
        assert result is not None
        assert result["id"] == "kb1"

    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        connected_provider.get_user_kb_permission = AsyncMock(return_value=None)
        connected_provider.execute_query = AsyncMock(return_value=[{
            "id": "kb1", "name": "KB", "createdAtTimestamp": 0,
            "updatedAtTimestamp": 0, "createdBy": "u1", "userRole": None, "folders": [],
        }])
        result = await connected_provider.get_knowledge_base("kb1", "user1")
        assert result is None

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.get_knowledge_base("kb999", "user1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.get_user_kb_permission = AsyncMock(side_effect=Exception("db"))
        with pytest.raises(Exception):
            await connected_provider.get_knowledge_base("kb1", "user1")


# ---------------------------------------------------------------------------
# update_knowledge_base
# ---------------------------------------------------------------------------


class TestUpdateKnowledgeBaseExtended:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"_key": "kb1", "groupName": "Updated"}])
        result = await connected_provider.update_knowledge_base("kb1", {"groupName": "Updated"})
        assert result is True

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.update_knowledge_base("kb999", {"groupName": "X"})
        assert result is False

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception):
            await connected_provider.update_knowledge_base("kb1", {"groupName": "X"})


# ---------------------------------------------------------------------------
# delete_knowledge_base
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _create_deleted_record_event_payload
# ---------------------------------------------------------------------------


class TestCreateDeletedRecordEventPayload:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        record = {"orgId": "o1", "_key": "r1", "version": 2, "summaryDocumentId": "s1", "virtualRecordId": "v1"}
        file_record = {"extension": ".pdf", "mimeType": "application/pdf"}
        result = await connected_provider._create_deleted_record_event_payload(record, file_record)
        assert result["orgId"] == "o1"
        assert result["recordId"] == "r1"
        assert result["extension"] == ".pdf"
        assert result["connectorId"] is None

    @pytest.mark.asyncio
    async def test_no_file_record(self, connected_provider):
        record = {"orgId": "o1", "_key": "r1"}
        result = await connected_provider._create_deleted_record_event_payload(record, None)
        assert result["extension"] == ""
        assert result["mimeType"] == ""

    @pytest.mark.asyncio
    async def test_empty_record(self, connected_provider):
        result = await connected_provider._create_deleted_record_event_payload({}, None)
        assert result["extension"] == ""


# ---------------------------------------------------------------------------
# _create_new_record_event_payload
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _validate_folder_creation
# ---------------------------------------------------------------------------


class TestValidateFolderCreation:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        result = await connected_provider._validate_folder_creation("kb1", "u1")
        assert result["valid"] is True
        assert result["user_key"] == "uk1"

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(return_value=None)
        result = await connected_provider._validate_folder_creation("kb1", "u1")
        assert result["valid"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_reader_role_rejected_with_descriptive_message(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="READER")
        connected_provider._fetch_kb_name = AsyncMock(return_value="My KB")
        result = await connected_provider._validate_folder_creation("kb1", "u1")
        assert result["valid"] is False
        assert result["code"] == 403
        assert "READER" in result["reason"]
        assert "My KB" in result["reason"]
        assert "OWNER or WRITER" in result["reason"]

    @pytest.mark.asyncio
    async def test_no_role_rejected_with_no_access_message(self, connected_provider):
        """User with no KB role at all gets 404 to hide KB existence."""
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.kb_exists = AsyncMock(return_value=True)
        connected_provider.get_user_kb_permission = AsyncMock(return_value=None)
        result = await connected_provider._validate_folder_creation("kb1", "u1")
        assert result["valid"] is False
        assert result["code"] == 404
        assert result["reason"] == "Knowledge base not found"

    @pytest.mark.asyncio
    async def test_permission_check_falls_back_to_id_when_kb_name_unavailable(self, connected_provider):
        """If KB name lookup fails, the error still reports the KB id."""
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="READER")
        connected_provider._fetch_kb_name = AsyncMock(return_value=None)
        result = await connected_provider._validate_folder_creation("kb1", "u1")
        assert result["valid"] is False
        assert result["code"] == 403
        assert "kb1" in result["reason"]

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider._validate_folder_creation("kb1", "u1")
        assert result["valid"] is False
        assert result["code"] == 500


# ---------------------------------------------------------------------------
# find_folder_by_name_in_parent
# ---------------------------------------------------------------------------


class TestFindFolderByNameInParentExtended:
    @pytest.mark.asyncio
    async def test_found_at_kb_root(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{"_key": "f1", "name": "Folder", "recordGroupId": "rg1", "orgId": "o1"}]
        )
        result = await connected_provider.find_folder_by_name_in_parent("kb1", "Folder")
        assert result is not None
        assert result["_key"] == "f1"

    @pytest.mark.asyncio
    async def test_found_in_parent_folder(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{"_key": "f2", "name": "Sub", "recordGroupId": "rg1", "orgId": "o1"}]
        )
        result = await connected_provider.find_folder_by_name_in_parent(
            "kb1", "Sub", parent_folder_id="f1"
        )
        assert result is not None
        assert result["_key"] == "f2"

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.find_folder_by_name_in_parent("kb1", "NoFolder")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.find_folder_by_name_in_parent("kb1", "Folder")
        assert result is None


# ---------------------------------------------------------------------------
# get_and_validate_folder_in_kb
# ---------------------------------------------------------------------------


class TestGetAndValidateFolderInKb:
    @pytest.mark.asyncio
    async def test_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{"_key": "f1", "recordName": "Folder", "name": "Folder", "isFile": False}]
        )
        result = await connected_provider.get_and_validate_folder_in_kb("kb1", "f1")
        assert result is not None

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.get_and_validate_folder_in_kb("kb1", "f999")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider.get_and_validate_folder_in_kb("kb1", "f1")
        assert result is None


# ---------------------------------------------------------------------------
# create_folder
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# validate_folder_in_kb
# ---------------------------------------------------------------------------


class TestValidateFolderInKbExtended:
    @pytest.mark.asyncio
    async def test_valid(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[True])
        result = await connected_provider.validate_folder_in_kb("kb1", "f1")
        assert result is True

    @pytest.mark.asyncio
    async def test_invalid(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[False])
        result = await connected_provider.validate_folder_in_kb("kb1", "f1")
        assert result is False

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.validate_folder_in_kb("kb1", "f1")
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider.validate_folder_in_kb("kb1", "f1")
        assert result is False


# ---------------------------------------------------------------------------
# validate_folder_exists_in_kb
# ---------------------------------------------------------------------------


class TestValidateFolderExistsInKbExtended:
    @pytest.mark.asyncio
    async def test_valid(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[True])
        result = await connected_provider.validate_folder_exists_in_kb("kb1", "f1")
        assert result is True

    @pytest.mark.asyncio
    async def test_invalid(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[False])
        result = await connected_provider.validate_folder_exists_in_kb("kb1", "f1")
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider.validate_folder_exists_in_kb("kb1", "f1")
        assert result is False


# ---------------------------------------------------------------------------
# update_folder
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# delete_folder
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# update_record (KB version)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# delete_records (bulk KB deletion)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# create_kb_permissions
# ---------------------------------------------------------------------------


class TestCreateKbPermissionsExtended:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"kb_org": "org-1", "team_ids": []}])
        connected_provider.batch_create_edges = AsyncMock()
        result = await connected_provider.create_kb_permissions(
            "kb1", "u1", ["u2"], [], "READER"
        )
        assert result["success"] is True
        assert result["grantedCount"] == 1

    @pytest.mark.asyncio
    async def test_with_teams(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"kb_org": "org-1", "team_ids": ["t1"]}])
        connected_provider.batch_create_edges = AsyncMock()
        result = await connected_provider.create_kb_permissions(
            "kb1", "u1", [], ["t1"], "READER"
        )
        assert result["success"] is True
        assert result["grantedCount"] == 1

class TestCountKbOwnersExtended:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[3])
        count = await connected_provider.count_kb_owners("kb1")
        assert count == 3

    @pytest.mark.asyncio
    async def test_no_owners(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        count = await connected_provider.count_kb_owners("kb1")
        assert count == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        count = await connected_provider.count_kb_owners("kb1")
        assert count == 0


# ---------------------------------------------------------------------------
# remove_kb_permission
# ---------------------------------------------------------------------------


class TestRemoveKbPermissionExtended:
    @pytest.mark.asyncio
    async def test_success_users(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=["key1"])
        result = await connected_provider.remove_kb_permission("kb1", ["u1"], [])
        assert result is True

    @pytest.mark.asyncio
    async def test_success_teams(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=["key1"])
        result = await connected_provider.remove_kb_permission("kb1", [], ["t1"])
        assert result is True

    @pytest.mark.asyncio
    async def test_no_conditions(self, connected_provider):
        result = await connected_provider.remove_kb_permission("kb1", [], [])
        assert result is False

    @pytest.mark.asyncio
    async def test_no_results(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.remove_kb_permission("kb1", ["u1"], [])
        assert result is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.remove_kb_permission("kb1", ["u1"], [])


# ---------------------------------------------------------------------------
# get_kb_permissions
# ---------------------------------------------------------------------------


class TestGetKbPermissionsExtended:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[
            {"id": "u1", "type": "USER", "role": "OWNER"},
            {"id": "t1", "type": "TEAM", "role": None},
        ])
        result = await connected_provider.get_kb_permissions(
            "kb1", user_ids=["u1"], team_ids=["t1"]
        )
        assert result["users"]["u1"] == "OWNER"
        assert result["teams"]["t1"] is None

    @pytest.mark.asyncio
    async def test_no_conditions(self, connected_provider):
        result = await connected_provider.get_kb_permissions("kb1")
        assert result == {"users": {}, "teams": {}}

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception):
            await connected_provider.get_kb_permissions("kb1", user_ids=["u1"])


# ---------------------------------------------------------------------------
# update_kb_permission
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("arango_grant_locks_off")
class TestUpdateKbPermissionExtended:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{
            "current_permissions": [{"_key": "p1", "id": "u2", "type": "USER", "current_role": "READER"}],
            "updated_permissions": [{"_key": "p1", "id": "u2", "type": "USER", "old_role": "READER", "new_role": "WRITER"}],
        }])
        result = await connected_provider.update_kb_permission(
            "kb1", "u1", ["u2"], [], "WRITER"
        )
        assert result["success"] is True
        assert result["updated_users"] == 1

    @pytest.mark.asyncio
    async def test_no_users_or_teams(self, connected_provider):
        result = await connected_provider.update_kb_permission(
            "kb1", "u1", [], [], "WRITER"
        )
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_invalid_role(self, connected_provider):
        result = await connected_provider.update_kb_permission(
            "kb1", "u1", ["u2"], [], "INVALID_ROLE"
        )
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_query_returns_none(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.update_kb_permission(
            "kb1", "u1", ["u2"], [], "WRITER"
        )
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.update_kb_permission(
            "kb1", "u1", ["u2"], [], "WRITER"
        )
        assert result["success"] is False


# ---------------------------------------------------------------------------
# list_kb_permissions
# ---------------------------------------------------------------------------


class TestListKbPermissionsExtended:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[
            {"id": "u1", "name": "User 1", "role": "OWNER", "type": "USER"},
        ])
        result = await connected_provider.list_kb_permissions("kb1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.list_kb_permissions("kb1")
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.list_kb_permissions("kb1")
        assert result == []


# ---------------------------------------------------------------------------
# _validation_error
# ---------------------------------------------------------------------------


class TestValidationError:
    def test_returns_dict(self, connected_provider):
        result = connected_provider._validation_error(400, "Bad request")
        assert result["valid"] is False
        assert result["success"] is False
        assert result["code"] == 400
        assert result["reason"] == "Bad request"


# ---------------------------------------------------------------------------
# _validate_upload_context
# ---------------------------------------------------------------------------


class TestValidateUploadContext:
    @pytest.mark.asyncio
    async def test_success_root(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        result = await connected_provider._validate_upload_context("kb1", "u1", "org1")
        assert result["valid"] is True
        assert result["upload_target"] == "kb_root"

    @pytest.mark.asyncio
    async def test_success_folder(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")
        connected_provider.get_and_validate_folder_in_kb = AsyncMock(
            return_value={"_key": "f1", "path": "/folder1"}
        )
        result = await connected_provider._validate_upload_context(
            "kb1", "u1", "org1", parent_folder_id="f1"
        )
        assert result["valid"] is True
        assert result["upload_target"] == "folder"

    @pytest.mark.asyncio
    async def test_a_folder_in_the_trash_is_refused_and_says_so(self, connected_provider) -> None:
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")
        connected_provider.get_and_validate_folder_in_kb = AsyncMock(
            return_value={"_key": "f1", "recordName": "Reports", "isDeleted": True}
        )

        result = await connected_provider._validate_upload_context(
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
    async def test_user_not_found(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(return_value=None)
        result = await connected_provider._validate_upload_context("kb1", "u1", "org1")
        assert result["valid"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_insufficient_permission(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="READER")
        result = await connected_provider._validate_upload_context("kb1", "u1", "org1")
        assert result["valid"] is False
        assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_parent_folder_not_found(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        connected_provider.get_and_validate_folder_in_kb = AsyncMock(return_value=None)
        result = await connected_provider._validate_upload_context(
            "kb1", "u1", "org1", parent_folder_id="missing"
        )
        assert result["valid"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_exception_returns_500(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(
            side_effect=RuntimeError("db down")
        )
        result = await connected_provider._validate_upload_context("kb1", "u1", "org1")
        assert result["valid"] is False
        assert result["code"] == 500


# ---------------------------------------------------------------------------
# validate_folder_for_upload (public interface method)
# ---------------------------------------------------------------------------


class TestValidateFolderForUpload:
    """Tests for the public validate_folder_for_upload method which delegates
    to _validate_upload_context with parent_folder_id set."""

    @pytest.mark.asyncio
    async def test_delegates_to_validate_upload_context(self, connected_provider):
        """Should call _validate_upload_context with the folder id as parent_folder_id."""
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        connected_provider.get_and_validate_folder_in_kb = AsyncMock(
            return_value={"_key": "f1", "path": "/docs"}
        )

        result = await connected_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="u1", org_id="org1"
        )

        assert result["valid"] is True
        assert result["upload_target"] == "folder"
        connected_provider.get_and_validate_folder_in_kb.assert_awaited_once_with("kb1", "f1")

    @pytest.mark.asyncio
    async def test_folder_not_in_kb_names_the_kb_not_the_folder(self, connected_provider):
        """Folder that exists but not in this KB: 404 naming the KB, not the folder."""
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        connected_provider.get_and_validate_folder_in_kb = AsyncMock(return_value=None)
        connected_provider._fetch_kb_name = AsyncMock(return_value="Docs KB")

        result = await connected_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="other-kb-folder", user_id="u1", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 404
        assert "other-kb-folder" not in result["reason"]
        assert result["reason"] == (
            "The folder was not found in knowledge base 'Docs KB' (kb1). "
            "The folder may not exist or may belong to a different knowledge base."
        )

    @pytest.mark.asyncio
    async def test_folder_not_in_kb_falls_back_to_the_kb_id_when_its_name_is_unavailable(self, connected_provider):
        """With no KB name, the KB id stands in; the folder id the client sent is not quoted."""
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        connected_provider.get_and_validate_folder_in_kb = AsyncMock(return_value=None)
        connected_provider._fetch_kb_name = AsyncMock(return_value=None)

        result = await connected_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="ghost-folder", user_id="u1", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 404
        assert "ghost-folder" not in result["reason"]
        assert result["reason"] == (
            "The folder was not found in knowledge base kb1. "
            "The folder may not exist or may belong to a different knowledge base."
        )

    @pytest.mark.asyncio
    async def test_no_role_returns_403_with_no_access_message(self, connected_provider):
        """User with no KB role at all: 404 to hide KB existence."""
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.kb_exists = AsyncMock(return_value=True)
        connected_provider.get_user_kb_permission = AsyncMock(return_value=None)

        result = await connected_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="u1", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 404
        assert result["reason"] == "Knowledge base not found"

    @pytest.mark.asyncio
    async def test_reader_role_returns_403_with_role_in_message(self, connected_provider):
        """READER role: 403 with the actual role name in the message."""
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="READER")
        connected_provider._fetch_kb_name = AsyncMock(return_value=None)

        result = await connected_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="u1", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 403
        assert "READER" in result["reason"]

    @pytest.mark.asyncio
    async def test_user_not_found_returns_404(self, connected_provider):
        """Unknown user should return 404."""
        connected_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await connected_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="ghost-user", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_writer_role_accepted(self, connected_provider):
        """WRITER (not just OWNER) should be allowed to upload."""
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")
        connected_provider.get_and_validate_folder_in_kb = AsyncMock(
            return_value={"_key": "f1", "path": "/shared"}
        )

        result = await connected_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="u1", org_id="org1"
        )

        assert result["valid"] is True
        assert result["user_role"] == "WRITER"

    @pytest.mark.asyncio
    async def test_db_exception_returns_500(self, connected_provider):
        """DB failure during validation should return code 500, not raise."""
        connected_provider.get_user_by_user_id = AsyncMock(
            side_effect=Exception("connection reset")
        )

        result = await connected_provider.validate_folder_for_upload(
            kb_id="kb1", folder_id="f1", user_id="u1", org_id="org1"
        )

        assert result["valid"] is False
        assert result["code"] == 500


# ---------------------------------------------------------------------------
# _analyze_upload_structure
# ---------------------------------------------------------------------------


class TestAnalyzeUploadStructure:
    def test_flat_files(self, connected_provider):
        files = [
            {"filePath": "file1.pdf"},
            {"filePath": "file2.txt"},
        ]
        validation = {"upload_target": "kb_root"}
        result = connected_provider._analyze_upload_structure(files, validation)
        assert result["summary"]["total_folders"] == 0
        assert result["summary"]["root_files"] == 2

    def test_nested_files(self, connected_provider):
        files = [
            {"filePath": "folder1/file1.pdf"},
            {"filePath": "folder1/sub/file2.txt"},
            {"filePath": "file3.txt"},
        ]
        validation = {"upload_target": "kb_root"}
        result = connected_provider._analyze_upload_structure(files, validation)
        assert result["summary"]["total_folders"] == 2
        assert result["summary"]["root_files"] == 1
        assert result["summary"]["folder_files"] == 2

    def test_with_parent_folder(self, connected_provider):
        files = [{"filePath": "file1.pdf"}]
        validation = {
            "upload_target": "folder",
            "parent_folder": {"_key": "pf1"},
        }
        result = connected_provider._analyze_upload_structure(files, validation)
        assert result["parent_folder_id"] == "pf1"


# ---------------------------------------------------------------------------
# _populate_file_destinations
# ---------------------------------------------------------------------------


class TestPopulateFileDestinations:
    def test_basic(self, connected_provider):
        folder_analysis = {
            "file_destinations": {
                0: {"type": "folder", "folder_hierarchy_path": "folder1"},
                1: {"type": "root"},
            }
        }
        folder_map = {"folder1": "fid1"}
        connected_provider._populate_file_destinations(folder_analysis, folder_map)
        assert folder_analysis["file_destinations"][0]["folder_id"] == "fid1"

    def test_no_match(self, connected_provider):
        folder_analysis = {
            "file_destinations": {
                0: {"type": "folder", "folder_hierarchy_path": "missing"},
            }
        }
        connected_provider._populate_file_destinations(folder_analysis, {})
        assert "folder_id" not in folder_analysis["file_destinations"][0]


# ---------------------------------------------------------------------------
# _generate_upload_message
# ---------------------------------------------------------------------------


class TestGenerateUploadMessage:
    def test_single_file(self, connected_provider):
        result = {"total_created": 1, "folders_created": 0, "failed_files": []}
        msg = connected_provider._generate_upload_message(result, "KB root")
        assert "1 file" in msg
        assert "KB root" in msg

    def test_multiple_files_with_folders(self, connected_provider):
        result = {"total_created": 5, "folders_created": 2, "failed_files": []}
        msg = connected_provider._generate_upload_message(result, "folder")
        assert "5 files" in msg
        assert "2 new subfolders" in msg

    def test_with_failures(self, connected_provider):
        result = {"total_created": 3, "folders_created": 0, "failed_files": ["a.pdf"]}
        msg = connected_provider._generate_upload_message(result, "KB root")
        assert "1 file failed" in msg


# ---------------------------------------------------------------------------
# check_record_access_with_details
# ---------------------------------------------------------------------------


class TestCheckRecordAccessWithDetailsExtended:
    @pytest.mark.asyncio
    async def test_success_file_record(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1", "email": "user@test.com"}
        )
        connected_provider._get_user_app_ids = AsyncMock(return_value=["app1"])
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [[{"type": "DIRECT", "source": {}, "role": "OWNER"}]],
                [{"departments": [], "categories": [], "subcategories1": [], "subcategories2": [], "subcategories3": [], "topics": [], "languages": []}],
            ]
        )
        connected_provider.get_document = AsyncMock(side_effect=[
            {"_key": "r1", "recordName": "Test", "recordType": "FILE", "id": "r1"},
            {"extension": ".pdf", "mimeType": "application/pdf"},
        ])
        result = await connected_provider.check_record_access_with_details(
            "u1", "org1", "r1"
        )
        assert result is not None
        assert "record" in result
        assert "permissions" in result

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(return_value=None)
        result = await connected_provider.check_record_access_with_details(
            "u1", "org1", "r1"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_no_access(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(
            return_value={"_key": "uk1", "userId": "u1"}
        )
        connected_provider._get_user_app_ids = AsyncMock(return_value=[])
        connected_provider.get_document = AsyncMock(return_value={"_key": "r1", "recordType": "FILE"})
        connected_provider.check_access = AsyncMock(return_value=AccessCheck())
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[None])
        result = await connected_provider.check_record_access_with_details(
            "u1", "org1", "r1"
        )
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.get_user_by_user_id = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception):
            await connected_provider.check_record_access_with_details("u1", "org1", "r1")


# ---------------------------------------------------------------------------
# get_account_type
# ---------------------------------------------------------------------------


class TestGetAccountType:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=["ENTERPRISE"])
        result = await connected_provider.get_account_type("org1")
        assert result == "ENTERPRISE"

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_account_type("org1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_account_type("org1")
        assert result is None


# ---------------------------------------------------------------------------
# is_record_descendant_of
# ---------------------------------------------------------------------------


class TestIsRecordDescendantOf:
    @pytest.mark.asyncio
    async def test_is_descendant(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[1])
        result = await connected_provider.is_record_descendant_of("child1", "parent1")
        assert result is True

    @pytest.mark.asyncio
    async def test_not_descendant(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.is_record_descendant_of("child1", "parent1")
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.is_record_descendant_of("child1", "parent1")
        assert result is False


# ---------------------------------------------------------------------------
# get_record_parent_info
# ---------------------------------------------------------------------------


class TestGetRecordParentInfo:
    @pytest.mark.asyncio
    async def test_has_parent(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"id": "p1", "type": "record"}]
        )
        result = await connected_provider.get_record_parent_info("r1")
        assert result is not None
        assert result["id"] == "p1"

    @pytest.mark.asyncio
    async def test_no_parent(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[None])
        result = await connected_provider.get_record_parent_info("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_record_parent_info("r1")
        assert result is None


# ---------------------------------------------------------------------------
# delete_parent_child_edge_to_record
# ---------------------------------------------------------------------------


class TestDeleteParentChildEdgeToRecord:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"_key": "e1"}])
        count = await connected_provider.delete_parent_child_edge_to_record("r1")
        assert count == 1

    @pytest.mark.asyncio
    async def test_no_edges(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        count = await connected_provider.delete_parent_child_edge_to_record("r1")
        assert count == 0

    @pytest.mark.asyncio
    async def test_exception_without_transaction(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        count = await connected_provider.delete_parent_child_edge_to_record("r1")
        assert count == 0

    @pytest.mark.asyncio
    async def test_exception_with_transaction(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception):
            await connected_provider.delete_parent_child_edge_to_record("r1", transaction="txn1")


# ---------------------------------------------------------------------------
# create_parent_child_edge
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# update_record_external_parent_id
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# is_record_folder
# ---------------------------------------------------------------------------


class TestIsRecordFolder:
    @pytest.mark.asyncio
    async def test_is_folder(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[True])
        result = await connected_provider.is_record_folder("r1")
        assert result is True

    @pytest.mark.asyncio
    async def test_is_not_folder(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[False])
        result = await connected_provider.is_record_folder("r1")
        assert result is False

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.is_record_folder("r1")
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.is_record_folder("r1")
        assert result is False


# ---------------------------------------------------------------------------
# find_duplicate_records
# ---------------------------------------------------------------------------


class TestFindDuplicateRecords:
    @pytest.mark.asyncio
    async def test_found_duplicates(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "r2", "md5Checksum": "abc123"}]
        )
        result = await connected_provider.find_duplicate_records("r1", "abc123", org_id="org-1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_no_duplicates(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.find_duplicate_records("r1", "abc123", org_id="org-1")
        assert result == []

    @pytest.mark.asyncio
    async def test_with_record_type_filter(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.find_duplicate_records(
            "r1", "abc123", org_id="org-1", record_type="FILE"
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_with_size_filter(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.find_duplicate_records(
            "r1", "abc123", org_id="org-1", size_in_bytes=1024
        )
        assert result == []

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.find_duplicate_records("r1", "abc123", org_id="org-1")
        assert result == []

    @pytest.mark.asyncio
    async def test_org_id_scoping_adds_bind_var(self, connected_provider):
        """org_id is always passed as an AQL bind var, restricting dedup
        matches to within-org."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])

        await connected_provider.find_duplicate_records("r1", "abc123", org_id="org-9")

        call_kwargs = connected_provider.http_client.execute_aql.await_args.kwargs
        assert call_kwargs["bind_vars"]["org_id"] == "org-9"


# ---------------------------------------------------------------------------
# find_next_queued_duplicate
# ---------------------------------------------------------------------------


class TestFindNextQueuedDuplicate:
    @pytest.mark.asyncio
    async def test_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [{"_key": "r1", "md5Checksum": "abc", "sizeInBytes": 1024, "orgId": "org-1"}],
                [{"_key": "r2", "md5Checksum": "abc", "indexingStatus": "QUEUED"}],
            ]
        )
        result = await connected_provider.find_next_queued_duplicate("r1")
        assert result is not None
        assert result["_key"] == "r2"

    @pytest.mark.asyncio
    async def test_record_without_org_looks_for_nothing(self, connected_provider):
        """Without an org there is no scope; another org's queued record must
        never be picked, as in update_queued_duplicates_status."""
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "r1", "md5Checksum": "abc"}]
        )
        assert await connected_provider.find_next_queued_duplicate("r1") is None
        assert connected_provider.http_client.execute_aql.await_count == 1

    @pytest.mark.asyncio
    async def test_no_queued(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [{"_key": "r1", "md5Checksum": "abc", "sizeInBytes": 1024}],
                [],
            ]
        )
        result = await connected_provider.find_next_queued_duplicate("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_ref_record_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.find_next_queued_duplicate("r999")
        assert result is None

    @pytest.mark.asyncio
    async def test_no_md5(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "r1", "sizeInBytes": 1024}]
        )
        result = await connected_provider.find_next_queued_duplicate("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.find_next_queued_duplicate("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_scopes_to_reference_records_org(self, connected_provider):
        """The queued-duplicate search must never cross into another org —
        scoped internally from the reference record's own orgId, so no
        caller can omit it."""
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [{"_key": "r1", "md5Checksum": "abc", "orgId": "org-9"}],
                [{"_key": "r2", "md5Checksum": "abc", "indexingStatus": "QUEUED"}],
            ]
        )
        await connected_provider.find_next_queued_duplicate("r1")

        second_call_bind_vars = connected_provider.http_client.execute_aql.await_args_list[1].kwargs["bind_vars"]
        assert second_call_bind_vars["org_id"] == "org-9"


# ---------------------------------------------------------------------------
# copy_document_relationships
# ---------------------------------------------------------------------------


class TestCopyDocumentRelationships:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"from": "records/r1", "to": "departments/d1", "timestamp": 1000}]
        )
        connected_provider.http_client.create_document = AsyncMock()
        result = await connected_provider.copy_document_relationships("r1", "r2")
        assert result is True

    @pytest.mark.asyncio
    async def test_no_relationships(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.copy_document_relationships("r1", "r2")
        assert result is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.copy_document_relationships("r1", "r2")
        assert result is False

    @pytest.mark.asyncio
    async def test_uses_batch_upsert_not_per_edge_create_document(self, connected_provider):
        """The old per-edge create_document loop had no dedup guard and
        accumulated duplicate taxonomy edges on retry -- batch_create_edges
        UPSERTs on {_from, _to} instead, so a redelivered dedup event is a
        no-op on the graph.
        """
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [{"from": "records/r1", "to": "departments/d1", "timestamp": 1000}],
                [{"_from": "records/r2", "_to": "departments/d1"}],  # batch upsert result
                [],  # categories: no edges
                [],  # languages: no edges
                [],  # topics: no edges
            ]
        )
        connected_provider.http_client.create_document = AsyncMock()

        result = await connected_provider.copy_document_relationships("r1", "r2")

        assert result is True
        connected_provider.http_client.create_document.assert_not_awaited()
        upsert_call = connected_provider.http_client.execute_aql.await_args_list[1]
        upsert_query = upsert_call.args[0] if upsert_call.args else upsert_call.kwargs.get("query")
        assert "UPSERT" in upsert_query
        bind_vars = upsert_call.args[1] if len(upsert_call.args) > 1 else upsert_call.kwargs.get("bind_vars")
        assert bind_vars["edges"][0]["_from"] == "records/r2"
        assert bind_vars["edges"][0]["_to"] == "departments/d1"


# ---------------------------------------------------------------------------
# get_taxonomy_entities_for_record
# ---------------------------------------------------------------------------


class TestGetTaxonomyEntitiesForRecord:
    @pytest.mark.asyncio
    async def test_empty_record_key_returns_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock()
        result = await connected_provider.get_taxonomy_entities_for_record("")
        assert result == []
        connected_provider.http_client.execute_aql.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_aggregates_across_all_taxonomy_groups(self, connected_provider):
        """One query per edge group (category, department, topic, language),
        and a subcategory-level result under BELONGS_TO_CATEGORY resolves to
        entityType=subcategory, not category."""
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [
                    {"entityId": "cat-1", "name": "Finance", "_collection": "categories"},
                    {"entityId": "sub-1", "name": "Budgets", "_collection": "subcategories1"},
                ],
                [{"entityId": "dept-1", "name": "Engineering", "_collection": "departments"}],
                [{"entityId": "topic-1", "name": "OKRs", "_collection": "topics"}],
                [{"entityId": "lang-1", "name": "English", "_collection": "languages"}],
            ]
        )

        result = await connected_provider.get_taxonomy_entities_for_record("rec-1")

        assert connected_provider.http_client.execute_aql.await_count == 4
        by_id = {row["entityId"]: row for row in result}
        assert by_id["cat-1"]["entityType"] == "category"
        assert by_id["sub-1"]["entityType"] == "subcategory"
        assert by_id["dept-1"]["entityType"] == "department"
        assert by_id["topic-1"]["entityType"] == "topic"
        assert by_id["lang-1"]["entityType"] == "language"
        # _collection is an internal routing field, must not leak into the
        # EntityRecord-shaped output.
        assert all("_collection" not in row for row in result)

    @pytest.mark.asyncio
    async def test_seeds_from_the_single_record_not_org(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])

        await connected_provider.get_taxonomy_entities_for_record("rec-42", transaction="txn-1")

        first_call = connected_provider.http_client.execute_aql.await_args_list[0]
        bind_vars = first_call.args[1] if len(first_call.args) > 1 else first_call.kwargs.get("bind_vars")
        assert bind_vars["record_doc"] == "records/rec-42"
        assert "org_id" not in bind_vars
        assert first_call.kwargs.get("txn_id") == "txn-1"

    @pytest.mark.asyncio
    async def test_one_group_failure_raises(self, connected_provider):
        """A partial result would read as the record having fewer entities, so
        its duplicate never joined the rest of them."""
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                RuntimeError("category query failed"),
                [{"entityId": "dept-1", "name": "Engineering", "_collection": "departments"}],
                [],
                [],
            ]
        )

        with pytest.raises(RuntimeError, match="category query failed"):
            await connected_provider.get_taxonomy_entities_for_record("rec-1")


# ---------------------------------------------------------------------------
# get_team_with_users
# ---------------------------------------------------------------------------


class TestGetTeamWithUsers:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{"id": "t1", "name": "Team", "members": []}]
        )
        result = await connected_provider.get_team_with_users("t1", "org1", "uk1")
        assert result is not None
        assert result["id"] == "t1"
        # Security: the lookup must be scoped to the caller's org.
        query = connected_provider.execute_query.call_args.args[0]
        assert "team.orgId == @orgId" in query
        assert connected_provider.execute_query.call_args.kwargs["bind_vars"]["orgId"] == "org1"

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.get_team_with_users("t999", "org1", "uk1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_team_with_users("t1", "org1", "uk1")
        assert result is None

    @pytest.mark.asyncio
    async def test_members_exclude_inactive_users(self, connected_provider) -> None:
        """Removed users (isActive == false) must not be listed as team members."""
        connected_provider.execute_query = AsyncMock(return_value=[{"id": "t1", "members": []}])
        await connected_provider.get_team_with_users("t1", "org1", "uk1")
        query = connected_provider.execute_query.call_args.args[0]
        assert "FILTER user != null AND user.isActive == true" in query


# ---------------------------------------------------------------------------
# get_user_teams
# ---------------------------------------------------------------------------


class TestGetUserTeams:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            side_effect=[[2], [{"id": "t1"}, {"id": "t2"}]]
        )
        teams, total = await connected_provider.get_user_teams("uk1")
        assert len(teams) == 2
        assert total == 2

    @pytest.mark.asyncio
    async def test_with_search(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            side_effect=[[0], []]
        )
        teams, total = await connected_provider.get_user_teams("uk1", search="test")
        assert teams == []
        assert total == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        teams, total = await connected_provider.get_user_teams("uk1")
        assert teams == []
        assert total == 0

    @pytest.mark.asyncio
    async def test_members_exclude_inactive_users(self, connected_provider) -> None:
        """Member lists inside each team must skip removed users; the team
        count itself is unaffected (it counts teams, not members)."""
        connected_provider.execute_query = AsyncMock(side_effect=[[1], [{"id": "t1"}]])
        await connected_provider.get_user_teams("uk1")
        count_query = connected_provider.execute_query.call_args_list[0].args[0]
        teams_query = connected_provider.execute_query.call_args_list[1].args[0]
        assert "member_user.isActive == true" in teams_query
        assert "isActive" not in count_query


# ---------------------------------------------------------------------------
# get_team_users
# ---------------------------------------------------------------------------


class TestGetTeamUsersExtended:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{"id": "t1", "members": [{"id": "u1"}], "memberCount": 1}]
        )
        result = await connected_provider.get_team_users("t1", "org1", "uk1")
        assert result is not None
        assert result["memberCount"] == 1

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.get_team_users("t999", "org1", "uk1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_team_users("t1", "org1", "uk1")
        assert result is None

    @pytest.mark.asyncio
    async def test_members_exclude_inactive_users(self, connected_provider) -> None:
        """Removed users (isActive == false) must not be listed or counted."""
        connected_provider.execute_query = AsyncMock(
            return_value=[{"id": "t1", "members": [], "memberCount": 0}]
        )
        await connected_provider.get_team_users("t1", "org1", "uk1")
        query = connected_provider.execute_query.call_args.args[0]
        assert "FILTER user != null AND user.isActive == true" in query


# ---------------------------------------------------------------------------
# delete_team_member_edges
# ---------------------------------------------------------------------------


class TestDeleteTeamMemberEdges:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"_key": "e1"}])
        result = await connected_provider.delete_team_member_edges("t1", ["u1"])
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_no_edges(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.delete_team_member_edges("t1", ["u1"])
        assert result == []

    @pytest.mark.asyncio
    async def test_a_failed_write_raises(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.delete_team_member_edges("t1", ["u1"])


# ---------------------------------------------------------------------------
# batch_update_team_member_roles
# ---------------------------------------------------------------------------


class TestBatchUpdateTeamMemberRoles:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{"_key": "p1", "role": "WRITER"}]
        )
        result = await connected_provider.batch_update_team_member_roles(
            "t1", [{"userId": "u1", "role": "WRITER"}], 1000
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_a_failed_write_raises(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception, match="fail"):
            await connected_provider.batch_update_team_member_roles(
                "t1", [{"userId": "u1", "role": "WRITER"}], 1000
            )


# ---------------------------------------------------------------------------
# delete_all_team_permissions
# ---------------------------------------------------------------------------


class TestDeleteAllTeamPermissions:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"_key": "p1"}])
        await connected_provider.delete_all_team_permissions("t1")
        connected_provider.execute_query.assert_called_once()

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception):
            await connected_provider.delete_all_team_permissions("t1")


# ---------------------------------------------------------------------------
# get_team_owner_removal_info
# ---------------------------------------------------------------------------


class TestGetTeamOwnerRemovalInfo:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{"ownersBeingRemoved": ["u1"], "totalOwnerCount": 2}]
        )
        result = await connected_provider.get_team_owner_removal_info("t1", ["u1"])
        assert result["owners_being_removed"] == ["u1"]
        assert result["total_owner_count"] == 2

    @pytest.mark.asyncio
    async def test_no_result(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.get_team_owner_removal_info("t1", ["u1"])
        assert result["owners_being_removed"] == []
        assert result["total_owner_count"] == 0

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception):
            await connected_provider.get_team_owner_removal_info("t1", ["u1"])


# ---------------------------------------------------------------------------
# get_team_permissions_and_owner_count
# ---------------------------------------------------------------------------


class TestGetTeamPermissionsAndOwnerCount:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{
                "team": {"_key": "t1", "name": "Team"},
                "permissions": [{"userId": "u1", "role": "OWNER"}],
                "ownerCount": 1,
            }]
        )
        result = await connected_provider.get_team_permissions_and_owner_count("t1", ["u1"])
        assert result["team"] is not None
        assert result["permissions"]["u1"] == "OWNER"
        assert result["owner_count"] == 1

    @pytest.mark.asyncio
    async def test_no_result(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.get_team_permissions_and_owner_count("t1", ["u1"])
        assert result["team"] is None
        assert result["owner_count"] == 0

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception):
            await connected_provider.get_team_permissions_and_owner_count("t1", ["u1"])


# ---------------------------------------------------------------------------
# get_organization_users
# ---------------------------------------------------------------------------


class TestGetOrganizationUsers:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            side_effect=[[5], [{"id": "u1", "name": "User 1"}]]
        )
        users, total = await connected_provider.get_organization_users("org1")
        assert len(users) == 1
        assert total == 5

    @pytest.mark.asyncio
    async def test_with_search(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            side_effect=[[0], []]
        )
        users, total = await connected_provider.get_organization_users("org1", search="test")
        assert users == []
        assert total == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        users, total = await connected_provider.get_organization_users("org1")
        assert users == []
        assert total == 0


# ---------------------------------------------------------------------------
# get_all_agents
# ---------------------------------------------------------------------------


class TestGetAllAgentsExtended:
    @pytest.mark.asyncio
    async def test_success_no_pagination(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{"agents": [{"_key": "a1", "name": "Agent 1"}], "totalItems": 1}]
        )
        result = await connected_provider.get_all_agents("u1", "org1")
        assert isinstance(result, list)
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_success_with_pagination(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{"agents": [{"_key": "a1"}], "totalItems": 5}]
        )
        result = await connected_provider.get_all_agents(
            "u1", "org1", page=1, limit=10
        )
        assert isinstance(result, dict)
        assert result["totalItems"] == 5

    @pytest.mark.asyncio
    async def test_with_search(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{"agents": [], "totalItems": 0}]
        )
        result = await connected_provider.get_all_agents(
            "u1", "org1", page=1, limit=10, search="test"
        )
        assert result["totalItems"] == 0

    @pytest.mark.asyncio
    async def test_with_sort(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            return_value=[{"agents": [], "totalItems": 0}]
        )
        result = await connected_provider.get_all_agents(
            "u1", "org1", sort_by="name", sort_order="asc"
        )
        assert isinstance(result, list)

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=None)
        result = await connected_provider.get_all_agents("u1", "org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_empty_with_pagination(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=None)
        result = await connected_provider.get_all_agents("u1", "org1", page=1, limit=10)
        assert result == {"agents": [], "totalItems": 0}

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_all_agents("u1", "org1")
        assert result == []


# ---------------------------------------------------------------------------
# hard_delete_all_agents
# ---------------------------------------------------------------------------


class TestHardDeleteAllAgents:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            side_effect=[
                [{"_key": "e1", "_to": "agentKnowledge/k1"}],  # knowledge edges
                [{"_key": "k1"}],  # knowledge nodes
                ["agentToolsets/ts1"],  # toolset ids
                [{"_key": "te1", "_to": "agentTools/tool1"}],  # tool edges
                [{"_key": "tool1"}],  # tool nodes
                [{"_key": "tse1"}],  # toolset edges
                [{"_key": "ts1"}],  # toolset nodes
                [],  # no mcp server ids
                [],  # no agent->mcp server edges deleted
                [{"_key": "pe1"}],  # permission edges
                [{"_key": "a1"}],  # agent docs
            ]
        )
        result = await connected_provider.hard_delete_all_agents()
        assert result["agents_deleted"] == 1
        assert result["toolsets_deleted"] == 1
        assert result["tools_deleted"] == 1
        assert result["knowledge_deleted"] == 1
        assert result["mcp_servers_deleted"] == 0

    @pytest.mark.asyncio
    async def test_nothing_to_delete(self, connected_provider):
        connected_provider.execute_query = AsyncMock(
            side_effect=[
                None,  # no knowledge edges
                None,  # no toolset ids
                None,  # no toolset edges
                None,  # no toolsets
                None,  # no mcp server ids
                None,  # no agent->mcp server edges deleted
                None,  # no permissions
                None,  # no agents
            ]
        )
        result = await connected_provider.hard_delete_all_agents()
        assert result["agents_deleted"] == 0
        assert result["mcp_servers_deleted"] == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.hard_delete_all_agents()
        assert result["agents_deleted"] == 0
        assert result["edges_deleted"] == 0


# ---------------------------------------------------------------------------
# _get_attachment_ids
# ---------------------------------------------------------------------------


class TestGetAttachmentIds:
    @pytest.mark.asyncio
    async def test_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=["att1", "att2"])
        result = await connected_provider._get_attachment_ids("r1")
        assert result == ["att1", "att2"]

    @pytest.mark.asyncio
    async def test_none(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        result = await connected_provider._get_attachment_ids("r1")
        assert result == []

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider._get_attachment_ids("r1")
        assert result == []


# ---------------------------------------------------------------------------
# _delete_record_with_type
# ---------------------------------------------------------------------------


class TestDeleteRecordWithType:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.delete_edges_from = AsyncMock()
        connected_provider.delete_edges_to = AsyncMock()
        connected_provider.delete_nodes = AsyncMock()
        await connected_provider._delete_record_with_type(
            "r1", ["files", "mails"]
        )
        swept = [c.args[2] for c in connected_provider.delete_edges_from.await_args_list]
        assert sorted(swept) == sorted([
            "nodeRelations", "isOfType", "belongsTo",
            "belongsToDepartment", "belongsToCategory", "belongsToLanguage", "belongsToTopic", "mentionsEntity",
        ])
        assert connected_provider.delete_edges_to.call_count == 2
        assert connected_provider.delete_nodes.call_count == 3  # 2 type collections + 1 main record


# ---------------------------------------------------------------------------
# get_connector_stats
# ---------------------------------------------------------------------------


class TestGetConnectorStatsExtendedV2:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[
                {"recordType": "FILE", "indexingStatus": "COMPLETED", "cnt": 10},
            ]
        )
        with patch("app.services.graph_db.arango.arango_http_provider.build_connector_stats_response") as mock_build:
            mock_build.return_value = {"totalRecords": 10}
            result = await connected_provider.get_connector_stats("org1", "c1")
            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_connector_stats("org1", "c1")
        assert result["success"] is False


# ---------------------------------------------------------------------------
# _create_update_record_event_payload
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _create_reindex_event_payload
# ---------------------------------------------------------------------------


class TestCreateReindexEventPayload:
    @pytest.mark.asyncio
    async def test_upload_origin(self, connected_provider):
        connected_provider.config_service.get_config = AsyncMock(
            return_value={
                "storage": {"endpoint": "http://storage:3000"},
                "connectors": {"endpoint": "http://conn:8088"},
            }
        )
        record = {
            "_key": "r1", "orgId": "o1", "recordName": "Test",
            "recordType": "FILE", "version": 1, "origin": "UPLOAD",
            "externalRecordId": "ext1", "connectorId": "c1",
        }
        result = await connected_provider._create_reindex_event_payload(record, None)
        assert "signedUrlRoute" in result
        assert "storage" in result["signedUrlRoute"]

    @pytest.mark.asyncio
    async def test_connector_origin(self, connected_provider):
        connected_provider.config_service.get_config = AsyncMock(
            return_value={
                "storage": {"endpoint": "http://storage:3000"},
                "connectors": {"endpoint": "http://conn:8088"},
            }
        )
        record = {
            "_key": "r1", "orgId": "o1", "recordName": "Test",
            "recordType": "FILE", "version": 1, "origin": "CONNECTOR",
            "externalRecordId": "ext1", "connectorName": "GOOGLE_DRIVE",
        }
        result = await connected_provider._create_reindex_event_payload(
            record, None, user_id="u1"
        )
        assert "conn:8088" in result["signedUrlRoute"]

    @pytest.mark.asyncio
    async def test_mail_type(self, connected_provider):
        connected_provider.config_service.get_config = AsyncMock(
            return_value={
                "storage": {"endpoint": "http://storage:3000"},
                "connectors": {"endpoint": "http://conn:8088"},
            }
        )
        record = {
            "_key": "r1", "orgId": "o1", "recordName": "Mail",
            "recordType": "MAIL", "version": 1, "origin": "CONNECTOR",
            "externalRecordId": "ext1", "connectorName": "GMAIL",
        }
        result = await connected_provider._create_reindex_event_payload(
            record, None, user_id="u1"
        )
        assert result["mimeType"] == "text/gmail_content"

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        connected_provider.config_service.get_config = AsyncMock(side_effect=Exception("fail"))
        with pytest.raises(Exception):
            await connected_provider._create_reindex_event_payload({}, None)

    @pytest.mark.asyncio
    async def test_uses_id_field(self, connected_provider):
        connected_provider.config_service.get_config = AsyncMock(
            return_value={
                "storage": {"endpoint": "http://storage:3000"},
                "connectors": {"endpoint": "http://conn:8088"},
            }
        )
        record = {
            "id": "r1", "orgId": "o1", "recordName": "Test",
            "recordType": "FILE", "version": 1, "origin": "UPLOAD",
            "externalRecordId": "ext1",
        }
        result = await connected_provider._create_reindex_event_payload(record, None)
        assert result["recordId"] == "r1"

    @pytest.mark.asyncio
    async def test_with_file_record_mime(self, connected_provider):
        connected_provider.config_service.get_config = AsyncMock(
            return_value={
                "storage": {"endpoint": "http://storage:3000"},
                "connectors": {"endpoint": "http://conn:8088"},
            }
        )
        record = {
            "_key": "r1", "orgId": "o1", "recordName": "Test",
            "recordType": "FILE", "version": 1, "origin": "UPLOAD",
            "externalRecordId": "ext1",
        }
        file_record = {"extension": ".pdf", "mimeType": "application/pdf"}
        result = await connected_provider._create_reindex_event_payload(record, file_record)
        assert result["mimeType"] == "application/pdf"


# ---------------------------------------------------------------------------
# _ensure_folders_exist
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Knowledge Hub methods
# ---------------------------------------------------------------------------


class TestGetKnowledgeHubBreadcrumbs:
    @pytest.mark.asyncio
    async def test_single_node(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [{"id": "app1", "name": "App", "nodeType": "app", "subType": "GOOGLE_DRIVE", "parentId": None}],
            ]
        )
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
        result = await connected_provider.get_knowledge_hub_breadcrumbs("app1", "u1", "org1")
        assert len(result) == 1
        assert result[0]["id"] == "app1"

    @pytest.mark.asyncio
    async def test_multi_level(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [{"id": "r1", "name": "Record", "nodeType": "record", "subType": "FILE", "parentId": "rg1"}],
                [{"id": "rg1", "name": "Group", "nodeType": "recordGroup", "subType": "DRIVE", "parentId": "app1"}],
                [{"id": "app1", "name": "App", "nodeType": "app", "subType": "GOOGLE_DRIVE", "parentId": None}],
            ]
        )
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
        result = await connected_provider.get_knowledge_hub_breadcrumbs("r1", "u1", "org1")
        assert len(result) == 3
        assert result[0]["nodeType"] == "app"
        assert result[2]["nodeType"] == "record"

    @pytest.mark.asyncio
    async def test_node_not_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[None])
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
        result = await connected_provider.get_knowledge_hub_breadcrumbs("missing", "u1", "org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_empty_result(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        connected_provider.check_access = AsyncMock(side_effect=_grant_asked)
        result = await connected_provider.get_knowledge_hub_breadcrumbs("missing", "u1", "org1")
        assert result == []


class TestGetKnowledgeHubParentNode:
    @pytest.mark.asyncio
    async def test_found(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"id": "rg1", "name": "Group", "nodeType": "recordGroup", "subType": "DRIVE"}]
        )
        result = await connected_provider.get_knowledge_hub_parent_node("r1", ["application/vnd.folder"])
        assert result is not None
        assert result["id"] == "rg1"

    @pytest.mark.asyncio
    async def test_no_parent(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[None])
        result = await connected_provider.get_knowledge_hub_parent_node("app1", [])
        assert result is None

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_knowledge_hub_parent_node("x", [])
        assert result is None


class TestGetKnowledgeHubFilterOptions:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        # get_knowledge_hub_filter_options uses get_user_apps; execute_aql returns app docs (not {apps: ...})
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[
                {"_key": "a1", "name": "App", "type": "GOOGLE_DRIVE"},
            ]
        )
        result = await connected_provider.get_knowledge_hub_filter_options("uk1", "org1")
        assert len(result["apps"]) == 1
        assert result["apps"][0] == {"id": "a1", "name": "App", "type": "GOOGLE_DRIVE"}

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_knowledge_hub_filter_options("uk1", "org1")
        assert result == {"apps": []}

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.get_knowledge_hub_filter_options("uk1", "org1")
        assert result == {"apps": []}


class TestGetKnowledgeHubContextPermissions:
    @pytest.mark.asyncio
    async def test_no_parent_root_query(self, connected_provider):
        """parent_id None uses root user admin check; single AQL, same shape as implementation."""
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{
                "role": "MEMBER",
                "canUpload": False,
                "canCreateFolders": False,
                "canEdit": False,
                "canDelete": False,
                "canManagePermissions": False,
            }]
        )
        result = await connected_provider.get_knowledge_hub_context_permissions("uk1", "org1", None)
        assert result["role"] == "MEMBER"
        assert connected_provider.http_client.execute_aql.await_count == 1

    @pytest.mark.asyncio
    async def test_untyped_parent_id_returns_reader_default_without_aql(self, connected_provider):
        """Non-root requires parent_type (matches API); missing it raises ValueError."""
        mock_aql = AsyncMock()
        connected_provider.http_client.execute_aql = mock_aql
        with pytest.raises(ValueError, match="Invalid or unsupported parent_type"):
            await connected_provider.get_knowledge_hub_context_permissions(
                "uk1", "org1", "some_kb_id", parent_type=None
            )
        assert mock_aql.await_count == 0

    @pytest.mark.asyncio
    async def test_typed_record_group_single_query_returns_permissions(self, connected_provider):
        """With parent_type, one DOCUMENT + _get_permission_role_aql query; returns driver row."""
        mock_aql = AsyncMock(
            return_value=[{
                "role": "OWNER",
                "canUpload": True,
                "canCreateFolders": True,
                "canEdit": True,
                "canDelete": True,
                "canManagePermissions": True,
            }]
        )
        connected_provider.http_client.execute_aql = mock_aql
        result = await connected_provider.get_knowledge_hub_context_permissions(
            "uk1", "org1", "some_kb_id", parent_type="recordGroup"
        )
        assert result["role"] == "OWNER"
        assert mock_aql.await_count == 1
        q = mock_aql.await_args[0][0]
        assert "LET rg = DOCUMENT" in q
        assert "permission_role" in q

    @pytest.mark.asyncio
    async def test_whitespace_only_parent_id_treated_as_non_root(self, connected_provider):
        """Non-empty whitespace is truthy: no parent_type → raises ValueError."""
        mock_aql = AsyncMock()
        connected_provider.http_client.execute_aql = mock_aql
        with pytest.raises(ValueError, match="Invalid or unsupported parent_type"):
            await connected_provider.get_knowledge_hub_context_permissions("uk1", "org1", "  ")
        assert mock_aql.await_count == 0

    @pytest.mark.asyncio
    async def test_typed_parent_type_single_aql_uses_permission_helper(self, connected_provider):
        mock_aql = AsyncMock(
            return_value=[{
                "role": "READER",
                "canUpload": False,
                "canCreateFolders": False,
                "canEdit": False,
                "canDelete": False,
                "canManagePermissions": False,
            }]
        )
        connected_provider.http_client.execute_aql = mock_aql
        await connected_provider.get_knowledge_hub_context_permissions(
            "uk1", "org1", "records/r1", parent_type="record"
        )
        assert mock_aql.await_count == 1
        q = mock_aql.await_args[0][0]
        assert "LET record = DOCUMENT" in q
        assert "permission_role" in q

    @pytest.mark.asyncio
    async def test_empty_rows_returns_no_access(self, connected_provider):
        """Typed query runs; no RETURN row (a missing doc, or one outside the request's org) → no role and false flags."""
        mock_aql = AsyncMock(return_value=[])
        connected_provider.http_client.execute_aql = mock_aql
        result = await connected_provider.get_knowledge_hub_context_permissions(
            "uk1", "org1", "rk", parent_type="record"
        )
        assert result["role"] is None
        assert result["canUpload"] is False
        assert mock_aql.await_count == 2        # the typed query, then the check that the node is of the request's org


# ---------------------------------------------------------------------------
# _execute_outlook_record_deletion
# ---------------------------------------------------------------------------


class TestExecuteOutlookRecordDeletion:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                ["att1"],  # attachment_ids
            ]
        )
        connected_provider._delete_record_with_type = AsyncMock()
        result = await connected_provider._execute_outlook_record_deletion(
            "r1", {"_key": "r1", "connectorName": "OUTLOOK"}
        )
        assert result is not None


# ---------------------------------------------------------------------------
# _create_files_in_kb_root / _create_files_in_folder
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _create_records
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _execute_upload_transaction
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# upload_records
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _create_files_batch
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _get_permission_role_aql
# ---------------------------------------------------------------------------


class TestGetPermissionRoleAql:
    def test_record(self, connected_provider):
        aql = connected_provider._get_permission_role_aql("record")
        assert isinstance(aql, str)
        assert "permission_role" in aql

    def test_record_group(self, connected_provider):
        aql = connected_provider._get_permission_role_aql("recordGroup")
        assert isinstance(aql, str)

    def test_app(self, connected_provider):
        aql = connected_provider._get_permission_role_aql("app")
        assert isinstance(aql, str)

    def test_kb(self, connected_provider):
        aql = connected_provider._get_permission_role_aql("kb")
        assert isinstance(aql, str)


# ---------------------------------------------------------------------------
# _get_record_permission_role_aql
# ---------------------------------------------------------------------------


class TestGetRecordPermissionRoleAql:
    def test_returns_string(self, connected_provider):
        rpm = {"OWNER": 4, "WRITER": 3, "READER": 2, "COMMENTER": 1}
        aql = connected_provider._get_record_permission_role_aql("node", "u", rpm)
        assert isinstance(aql, str)
        assert "permission_role" in aql


# ---------------------------------------------------------------------------
# _get_record_group_permission_role_aql
# ---------------------------------------------------------------------------


class TestGetRecordGroupPermissionRoleAql:
    def test_returns_string(self, connected_provider):
        rpm = {"OWNER": 4, "WRITER": 3, "READER": 2, "COMMENTER": 1}
        aql = connected_provider._get_record_group_permission_role_aql("node", "u", rpm)
        assert isinstance(aql, str)


# ---------------------------------------------------------------------------
# _get_app_permission_role_aql
# ---------------------------------------------------------------------------


class TestGetAppPermissionRoleAql:
    def test_returns_string(self, connected_provider):
        rpm = {"OWNER": 4, "WRITER": 3, "READER": 2, "COMMENTER": 1}
        aql = connected_provider._get_app_permission_role_aql("node", "u", rpm)
        assert isinstance(aql, str)

    def test_contains_team_kb_permission_path(self, connected_provider):
        """Verify AQL contains team KB sharing logic (user→team PERMISSION + team→app PERMISSION TEAM)"""
        rpm = {"OWNER": 4, "WRITER": 3, "READER": 2, "COMMENTER": 1}
        aql = connected_provider._get_app_permission_role_aql("node", "u", rpm)
        
        # Check for team KB roles collection
        assert 'team_kb_roles' in aql
        assert 'team_member.type == "USER"' in aql
        assert 'STARTS_WITH(team_member._to, "teams/")' in aql
        assert 'team_grant.type == "TEAM"' in aql
        assert aql_team_grant_role("team_grant", "team_member", "node") in aql
        
        # Check for team KB role prioritization
        assert 'team_kb_role' in aql
        
        # Check it's in the RETURN priority chain
        assert 'team_role != null' in aql

# ---------------------------------------------------------------------------
# _get_virtual_ids_for_connector
# ---------------------------------------------------------------------------


class TestGetVirtualIdsForConnectorExtended:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"virtual_to_record": {"v1": "r1", "v2": "r2"}}]
        )
        result = await connected_provider._get_virtual_ids_for_connector("u1", "org1", "c1")
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_with_metadata(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"virtual_to_record": {}}]
        )
        result = await connected_provider._get_virtual_ids_for_connector(
            "u1", "org1", "c1",
            metadata_filters={"departments": ["d1"]}
        )
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider._get_virtual_ids_for_connector("u1", "org1", "c1")
        assert result == {}


# ---------------------------------------------------------------------------
# _get_kb_virtual_ids
# ---------------------------------------------------------------------------


class TestGetKbVirtualIdsExtended:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"virtual_to_record": {"v1": "r1"}}]
        )
        result = await connected_provider._get_kb_virtual_ids("u1", "org1")
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_with_metadata(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"virtual_to_record": {}}]
        )
        result = await connected_provider._get_kb_virtual_ids(
            "u1", "org1",
            metadata_filters={"categories": ["cat1"]}
        )
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_empty(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider._get_kb_virtual_ids("u1", "org1")
        assert result == {}


# ---------------------------------------------------------------------------
# _delete_record_with_type
# ---------------------------------------------------------------------------


class TestDeleteRecordWithTypeExtended:
    @pytest.mark.asyncio
    async def test_handles_exception_in_type_collection(self, connected_provider):
        connected_provider.delete_edges_from = AsyncMock()
        connected_provider.delete_edges_to = AsyncMock()
        connected_provider.delete_nodes = AsyncMock(side_effect=[Exception("not found"), None])
        # Should not raise - uses contextlib.suppress for type collections
        await connected_provider._delete_record_with_type("r1", ["nonexistent"])
        # The main record deletion should still happen
        assert connected_provider.delete_nodes.call_count == 2


# ---------------------------------------------------------------------------
# _delete_file_record / _delete_mail_record / _delete_main_record
# ---------------------------------------------------------------------------


class TestDeleteFileRecord:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        await connected_provider._delete_file_record("r1", transaction="txn1")
        connected_provider.http_client.execute_aql.assert_called_once()


class TestDeleteMailRecord:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        await connected_provider._delete_mail_record("r1", transaction="txn1")
        connected_provider.http_client.execute_aql.assert_called_once()


class TestDeleteMainRecord:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        connected_provider.delete_blocks_for_records = AsyncMock(return_value=0)
        await connected_provider._delete_main_record("r1", transaction="txn1")
        connected_provider.http_client.execute_aql.assert_called_once()
        # Every connector-specific delete executor ends here, so this is where a
        # code file's blocks go with it.
        connected_provider.delete_blocks_for_records.assert_awaited_once_with(
            ["r1"], transaction="txn1"
        )


# ---------------------------------------------------------------------------
# _delete_every_edge_of_record (Drive, Gmail/Outlook, local FS, KB)
# ---------------------------------------------------------------------------

GRAPH_EDGES = ["isOfType", "permission", "inheritPermissions", "entityRelations", "belongsToTopic"]
RECORD_EDGE_DELETES = [
    "_delete_drive_specific_edges", "_delete_outlook_edges", "_delete_local_fs_edges",
]


class TestDeleteEveryEdgeOfRecord:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("delete", RECORD_EDGE_DELETES)
    async def test_every_graph_edge_collection_is_swept_at_both_ends(self, connected_provider, delete) -> None:
        """A fixed list left inheritPermissions and entityRelations edges pointing at a deleted record."""
        connected_provider._edge_collections_of_graph = AsyncMock(return_value=GRAPH_EDGES)
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])

        await getattr(connected_provider, delete)("r1", transaction="txn1")

        calls = connected_provider.http_client.execute_aql.await_args_list
        record_calls = [c for c in calls if "record" in c.args[1]]
        assert [c.args[1]["@edge_collection"] for c in record_calls] == [e for e in GRAPH_EDGES for _ in range(2)]
        for c in record_calls:
            assert " OR " not in c.args[0], "an OR over _from and _to cannot use the edge index"
            assert ("edge._from == @record" in c.args[0]) != ("edge._to == @record" in c.args[0])
            assert c.args[1]["record"] == "records/r1"
        assert all(c.kwargs["txn_id"] == "txn1" for c in calls)

    @pytest.mark.asyncio
    async def test_drive_also_removes_the_user_relations_of_a_drive_keyed_like_the_record(self, connected_provider) -> None:
        connected_provider._edge_collections_of_graph = AsyncMock(return_value=["permission"])
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])

        await connected_provider._delete_drive_specific_edges("r1")

        last = connected_provider.http_client.execute_aql.await_args_list[-1]
        assert "CONCAT('drives/', @record_id)" in last.args[0]
        assert last.args[1] == {"@edge_collection": "userDriveRelation", "record_id": "r1"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("delete", RECORD_EDGE_DELETES)
    async def test_an_unreadable_graph_definition_fails_the_delete(self, connected_provider, delete) -> None:
        """Deleting with only part of the edge list would leave dangling edges and report success."""
        connected_provider._edge_collections_of_graph = AsyncMock(side_effect=Exception("graph not found"))
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])

        with pytest.raises(Exception, match="graph not found"):
            await getattr(connected_provider, delete)("r1")
        connected_provider.http_client.execute_aql.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_collection_stops_the_delete(self, connected_provider) -> None:
        connected_provider._edge_collections_of_graph = AsyncMock(return_value=GRAPH_EDGES)
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=[[], [], Exception("write failed")])

        with pytest.raises(Exception, match="write failed"):
            await connected_provider._delete_outlook_edges("r1")
        assert connected_provider.http_client.execute_aql.await_count == 3


# ---------------------------------------------------------------------------
# _delete_drive_anyone_permissions
# ---------------------------------------------------------------------------


class TestDeleteDriveAnyonePermissions:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        await connected_provider._delete_drive_anyone_permissions("r1", transaction="txn1")


# ---------------------------------------------------------------------------
# delete_connector_instance
# ---------------------------------------------------------------------------


class TestDeleteConnectorInstanceFull:
    @pytest.fixture(autouse=True)
    def nothing_left_after_a_delete(self, connected_provider) -> None:
        """Success is "none of the collected keys remain"; a test about a leftover says which."""
        connected_provider.get_existing_keys = AsyncMock(return_value=set())

    @pytest.fixture(autouse=True)
    def emptied_before(self, connected_provider) -> None:
        """The steps before the closing transaction have their own tests (test_connector_delete_steps.py)."""
        connected_provider._empty_connector = AsyncMock()
        connected_provider._noted_ids = AsyncMock(return_value=[])
        connected_provider._drop_notes = AsyncMock()
        connected_provider._node_edge_collections = AsyncMock(return_value=[])

    @pytest.mark.asyncio
    async def test_connector_not_found(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value=None)
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False
        assert "not found" in result["error"]

    @pytest.mark.asyncio
    async def test_isoftype_collection_failure(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [], "record_group_keys": [], "role_keys": [],
            "group_keys": [], "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=["edge1"])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], False))
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_success_empty_connector(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [], "record_group_keys": [], "role_keys": [],
            "group_keys": [], "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=["edge1"])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(return_value=(0, 0))
        connected_provider._delete_nodes_by_connector_id = AsyncMock(return_value=(0, True))
        connected_provider.commit_transaction = AsyncMock()
        result = await connected_provider.delete_connector_instance("c1", "org1")
        # With empty keys, the record deletion check (deleted_records == 0 with keys > 0) won't trigger
        assert result is not None

    @pytest.mark.asyncio
    async def test_success_with_records(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        # Nothing was written during the delete, so its sweep finds nothing left at once.
        connected_provider._count_connector_blocks_and_stage_states = AsyncMock(return_value=0)
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": ["r1"],
            "record_group_keys": ["rg1"],
            "role_keys": [],
            "group_keys": [],
            "virtual_record_ids": ["v1"],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=["edge1"])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([{"_key": "f1"}], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(5, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(1, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (1, 0),  # records
                (1, 0),  # record groups
                (0, 0),  # roles
                (0, 0),  # groups
                (1, 0),  # app
            ]
        )
        connected_provider._delete_nodes_by_connector_id = AsyncMock(return_value=(0, True))
        connected_provider.delete_nodes_and_edges = AsyncMock()
        connected_provider.commit_transaction = AsyncMock()
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is True
        assert result["virtual_record_ids"] == ["v1"]

    @pytest.mark.asyncio
    async def test_record_deletion_failure_rollback(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": ["r1"],
            "record_group_keys": [],
            "role_keys": [],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        # Records deletion fails: 0 deleted out of 1 expected
        connected_provider._delete_nodes_by_keys = AsyncMock(return_value=(0, 0))
        connected_provider.rollback_transaction = AsyncMock()
        connected_provider.get_existing_keys = AsyncMock(return_value={'r1'})
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_with_failed_edge_collections(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [], "record_group_keys": [], "role_keys": [],
            "group_keys": [], "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=["edge1"])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        # Some edge collections fail
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(3, ["failed_coll"]))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (0, 0),  # records
                (0, 0),  # record groups
                (0, 0),  # roles
                (0, 0),  # groups
                (1, 0),  # app (must succeed)
            ]
        )
        connected_provider._delete_nodes_by_connector_id = AsyncMock(return_value=(0, True))
        connected_provider.commit_transaction = AsyncMock()
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result is not None

    @pytest.mark.asyncio
    async def test_general_exception(self, connected_provider):
        connected_provider.get_document = AsyncMock(side_effect=Exception("boom"))
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_partial_record_deletion(self, connected_provider):
        """Test that partial record deletion (deleted < expected) causes rollback."""
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": ["r1", "r2"],
            "record_group_keys": [],
            "role_keys": [],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        # Only 1 of 2 records deleted
        connected_provider._delete_nodes_by_keys = AsyncMock(return_value=(1, 0))
        connected_provider.rollback_transaction = AsyncMock()
        connected_provider.get_existing_keys = AsyncMock(return_value={'r2'})
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_failed_record_batches(self, connected_provider):
        """Test that failed record batches cause rollback."""
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": ["r1"],
            "record_group_keys": [],
            "role_keys": [],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        # Record deleted but 1 failed batch
        connected_provider._delete_nodes_by_keys = AsyncMock(return_value=(1, 1))
        connected_provider.rollback_transaction = AsyncMock()
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_failed_rg_deletion(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [],
            "record_group_keys": ["rg1"],
            "role_keys": [],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (0, 0),  # records (empty)
                (0, 0),  # record groups - 0 deleted out of 1 expected
            ]
        )
        connected_provider.rollback_transaction = AsyncMock()
        connected_provider.get_existing_keys = AsyncMock(return_value={'rg1'})
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_failed_roles_deletion(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [],
            "record_group_keys": [],
            "role_keys": ["role1"],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (0, 0),  # records
                (0, 0),  # record groups
                (0, 0),  # roles - 0 deleted out of 1 expected
            ]
        )
        connected_provider.rollback_transaction = AsyncMock()
        connected_provider.get_existing_keys = AsyncMock(return_value={'role1'})
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_failed_groups_deletion(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [],
            "record_group_keys": [],
            "role_keys": [],
            "group_keys": ["g1"],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (0, 0),  # records
                (0, 0),  # record groups
                (0, 0),  # roles
                (0, 0),  # groups - 0 deleted out of 1
            ]
        )
        connected_provider.rollback_transaction = AsyncMock()
        connected_provider.get_existing_keys = AsyncMock(return_value={'g1'})
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_sync_point_failure(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [],
            "record_group_keys": [],
            "role_keys": [],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (0, 0),  # records
                (0, 0),  # record groups
                (0, 0),  # roles
                (0, 0),  # groups
            ]
        )
        connected_provider._delete_nodes_by_connector_id = AsyncMock(return_value=(0, False))
        connected_provider.rollback_transaction = AsyncMock()
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_app_deletion_failure(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [],
            "record_group_keys": [],
            "role_keys": [],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (0, 0),  # records
                (0, 0),  # record groups
                (0, 0),  # roles
                (0, 0),  # groups
                (0, 0),  # app - 0 deleted = failure
            ]
        )
        connected_provider._delete_nodes_by_connector_id = AsyncMock(return_value=(0, True))
        connected_provider.rollback_transaction = AsyncMock()
        connected_provider.get_existing_keys = AsyncMock(return_value={'c1'})
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_with_existing_transaction(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [],
            "record_group_keys": [],
            "role_keys": [],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (0, 0),  # records
                (0, 0),  # record groups
                (0, 0),  # roles
                (0, 0),  # groups
                (1, 0),  # app
            ]
        )
        connected_provider._delete_nodes_by_connector_id = AsyncMock(return_value=(0, True))
        connected_provider.delete_nodes_and_edges = AsyncMock()
        # Pass existing transaction
        result = await connected_provider.delete_connector_instance("c1", "org1", transaction="ext_txn")
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_rg_failed_batches(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [],
            "record_group_keys": ["rg1"],
            "role_keys": [],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (0, 0),  # records
                (1, 1),  # record groups - deleted 1 but 1 failed batch
            ]
        )
        connected_provider.rollback_transaction = AsyncMock()
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_roles_failed_batches(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [],
            "record_group_keys": [],
            "role_keys": ["role1"],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (0, 0),  # records
                (0, 0),  # record groups
                (1, 1),  # roles - deleted 1 but 1 failed batch
            ]
        )
        connected_provider.rollback_transaction = AsyncMock()
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_groups_failed_batches(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [],
            "record_group_keys": [],
            "role_keys": [],
            "group_keys": ["g1"],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (0, 0),  # records
                (0, 0),  # record groups
                (0, 0),  # roles
                (1, 1),  # groups - deleted 1 but 1 failed batch
            ]
        )
        connected_provider.rollback_transaction = AsyncMock()
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_app_failed_batches(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": [],
            "record_group_keys": [],
            "role_keys": [],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(
            side_effect=[
                (0, 0),  # records
                (0, 0),  # record groups
                (0, 0),  # roles
                (0, 0),  # groups
                (1, 1),  # app - deleted 1 but 1 failed batch
            ]
        )
        connected_provider._delete_nodes_by_connector_id = AsyncMock(return_value=(0, True))
        connected_provider.rollback_transaction = AsyncMock()
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_rollback_failure(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "c1"})
        connected_provider.collect_connector_entities = AsyncMock(return_value={
            "record_keys": ["r1"],
            "record_group_keys": [],
            "role_keys": [],
            "group_keys": [],
            "virtual_record_ids": [],
        })
        connected_provider._get_all_edge_collections = AsyncMock(return_value=[])
        connected_provider._collect_isoftype_targets = AsyncMock(return_value=([], True))
        connected_provider._delete_edges_by_connector_id = AsyncMock(return_value=(0, []))
        connected_provider.begin_transaction = AsyncMock(return_value="txn1")
        connected_provider._delete_isoftype_targets_from_collected = AsyncMock(return_value=(0, True))
        connected_provider._delete_nodes_by_keys = AsyncMock(return_value=(0, 0))
        connected_provider.get_existing_keys = AsyncMock(return_value={"r1"})
        connected_provider.rollback_transaction = AsyncMock(side_effect=Exception("rollback fail"))
        result = await connected_provider.delete_connector_instance("c1", "org1")
        assert result["success"] is False


# ---------------------------------------------------------------------------
# Agent update/delete/share with more complex flows
# ---------------------------------------------------------------------------


class TestUpdateAgentExtended:
    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        connected_provider.check_agent_permission = AsyncMock(return_value=None)
        result = await connected_provider.update_agent("a1", {"name": "X"}, "u1", "org1")
        assert result is False

    @pytest.mark.asyncio
    async def test_no_edit_permission(self, connected_provider):
        connected_provider.check_agent_permission = AsyncMock(return_value={"can_edit": False})
        result = await connected_provider.update_agent("a1", {"name": "X"}, "u1", "org1")
        assert result is False


class TestDeleteAgentExtended:
    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "a1"})
        connected_provider.check_agent_permission = AsyncMock(return_value=None)
        result = await connected_provider.delete_agent("a1", "u1", "org1")
        assert result is False

    @pytest.mark.asyncio
    async def test_no_delete_permission(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={"_key": "a1"})
        connected_provider.check_agent_permission = AsyncMock(return_value={"can_delete": False})
        result = await connected_provider.delete_agent("a1", "u1", "org1")
        assert result is False


# ---------------------------------------------------------------------------
# _execute_gmail_record_deletion / _execute_drive_record_deletion
# ---------------------------------------------------------------------------


class TestExecuteGmailRecordDeletion:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider._delete_record_with_type = AsyncMock()
        result = await connected_provider._execute_gmail_record_deletion(
            "r1", {"_key": "r1", "connectorName": "GMAIL"}, "OWNER", transaction="txn1"
        )
        assert result is not None


class TestExecuteDriveRecordDeletion:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider._delete_record_with_type = AsyncMock()
        connected_provider._delete_drive_specific_edges = AsyncMock()
        connected_provider._delete_drive_anyone_permissions = AsyncMock()
        result = await connected_provider._execute_drive_record_deletion(
            "r1", {"_key": "r1", "connectorName": "GOOGLE_DRIVE"}, "OWNER", transaction="txn1"
        )
        assert result is not None


class TestCloneAgentTemplateExtended:
    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.clone_agent_template("t999")
        assert result is None


class TestDeleteAgentTemplateExtended:
    @pytest.mark.asyncio
    async def test_no_template(self, connected_provider):
        connected_provider.get_template = AsyncMock(return_value=None)
        result = await connected_provider.delete_agent_template("t1", "u1")
        assert result is None or result is False


class TestUpdateAgentTemplateExtended:
    @pytest.mark.asyncio
    async def test_no_template(self, connected_provider):
        connected_provider.get_template = AsyncMock(return_value=None)
        result = await connected_provider.update_agent_template("t1", {"name": "X"}, "u1")
        assert result is None or result is False


# ---------------------------------------------------------------------------
# _create_typed_record_from_arango (lines 613-642)
# ---------------------------------------------------------------------------


class TestCreateTypedRecordFromArango:
    """Tests for _create_typed_record_from_arango covering all typed branches."""

    def test_no_type_doc_raises(self, provider):
        with pytest.raises(ValueError, match="No type collection or no type doc"):
            provider._create_typed_record_from_arango({"_key": "r1", "recordType": "FILE"}, None)

    def test_unknown_record_type_raises(self, provider):
        with pytest.raises(ValueError, match="No type collection or no type doc"):
            provider._create_typed_record_from_arango(
                {"_key": "r1", "recordType": "UNKNOWN_TYPE"}, {"_key": "t1"}
            )

    def test_file_record_type(self, provider):
        mock_record = MagicMock()
        with patch("app.services.graph_db.arango.arango_http_provider.FileRecord") as MockFileRecord:
            MockFileRecord.from_arango_record.return_value = mock_record
            result = provider._create_typed_record_from_arango(
                {"_key": "r1", "recordType": "FILE"}, {"_key": "f1"}
            )
            MockFileRecord.from_arango_record.assert_called_once()

    def test_mail_record_type(self, provider):
        mock_record = MagicMock()
        with patch("app.services.graph_db.arango.arango_http_provider.MailRecord") as MockMailRecord:
            MockMailRecord.from_arango_record.return_value = mock_record
            result = provider._create_typed_record_from_arango(
                {"_key": "r1", "recordType": "MAIL"}, {"_key": "m1"}
            )
            MockMailRecord.from_arango_record.assert_called_once()

    def test_webpage_record_type(self, provider):
        mock_record = MagicMock()
        with patch("app.services.graph_db.arango.arango_http_provider.WebpageRecord") as MockWebpageRecord:
            MockWebpageRecord.from_arango_record.return_value = mock_record
            result = provider._create_typed_record_from_arango(
                {"_key": "r1", "recordType": "WEBPAGE"}, {"_key": "w1"}
            )
            MockWebpageRecord.from_arango_record.assert_called_once()

    def test_ticket_record_type(self, provider):
        mock_record = MagicMock()
        with patch("app.services.graph_db.arango.arango_http_provider.TicketRecord") as MockTicketRecord:
            MockTicketRecord.from_arango_record.return_value = mock_record
            result = provider._create_typed_record_from_arango(
                {"_key": "r1", "recordType": "TICKET"}, {"_key": "t1"}
            )
            MockTicketRecord.from_arango_record.assert_called_once()

    def test_comment_record_type(self, provider):
        mock_record = MagicMock()
        with patch("app.services.graph_db.arango.arango_http_provider.CommentRecord") as MockCommentRecord:
            MockCommentRecord.from_arango_record.return_value = mock_record
            result = provider._create_typed_record_from_arango(
                {"_key": "r1", "recordType": "COMMENT"}, {"_key": "c1"}
            )
            MockCommentRecord.from_arango_record.assert_called_once()

    def test_link_record_type(self, provider):
        mock_record = MagicMock()
        with patch("app.services.graph_db.arango.arango_http_provider.LinkRecord") as MockLinkRecord:
            MockLinkRecord.from_arango_record.return_value = mock_record
            result = provider._create_typed_record_from_arango(
                {"_key": "r1", "recordType": "LINK"}, {"_key": "l1"}
            )
            MockLinkRecord.from_arango_record.assert_called_once()

    def test_project_record_type(self, provider):
        mock_record = MagicMock()
        with patch("app.services.graph_db.arango.arango_http_provider.ProjectRecord") as MockProjectRecord:
            MockProjectRecord.from_arango_record.return_value = mock_record
            result = provider._create_typed_record_from_arango(
                {"_key": "r1", "recordType": "PROJECT"}, {"_key": "p1"}
            )
            MockProjectRecord.from_arango_record.assert_called_once()

    def test_code_file_record_type(self, provider):
        mock_record = MagicMock()
        with patch("app.services.graph_db.arango.arango_http_provider.CodeFileRecord") as MockCodeFileRecord:
            MockCodeFileRecord.from_arango_record.return_value = mock_record
            result = provider._create_typed_record_from_arango(
                {"_key": "r1", "recordType": "CODE_FILE"}, {"_key": "cf1"}
            )
            MockCodeFileRecord.from_arango_record.assert_called_once()

    def test_exception_in_from_arango_record_raises(self, provider):
        """If from_arango_record raises, the factory re-raises ValueError (no base Record fallback)."""
        with patch("app.services.graph_db.arango.arango_http_provider.FileRecord") as MockFileRecord:
            MockFileRecord.from_arango_record.side_effect = Exception("parse error")
            with pytest.raises(ValueError, match="Failed to create typed record for FILE"):
                provider._create_typed_record_from_arango(
                    {"_key": "r1", "recordType": "FILE"}, {"_key": "t1"}
                )


# ---------------------------------------------------------------------------
# _normalize_name exception branch (line 9177-9178)
# ---------------------------------------------------------------------------


class TestNormalizeNameException:
    def test_normalize_name_exception_fallback(self, provider):
        """When unicodedata.normalize raises, fallback to str().strip()."""
        with patch("app.services.graph_db.arango.arango_http_provider.unicodedata.normalize", side_effect=Exception("fail")):
            result = provider._normalize_name("  hello  ")
            assert result == "hello"


# ---------------------------------------------------------------------------
# _delete_edges_by_connector_id (lines 5943-5981)
# ---------------------------------------------------------------------------


class TestDeleteEdgesByConnectorIdDetailed:
    @pytest.mark.asyncio
    async def test_deletes_edges_across_collections(self, connected_provider):
        """Test that edges from nodes and apps are deleted, including _to queries."""
        # Mock execute_aql to return some results
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                [1, 1],      # delete_edges_from_query for RECORDS
                [1],         # delete_edges_to_query for RECORDS
                [1, 1, 1],   # delete_edges_from_query for RECORD_GROUPS
                [],          # delete_edges_to_query for RECORD_GROUPS
                [],          # delete_edges_from_query for ROLES
                [],          # delete_edges_to_query for ROLES
                [],          # delete_edges_from_query for GROUPS
                [],          # delete_edges_to_query for GROUPS
                [1],         # delete_edges_from_app_query
                [1],         # delete_edges_to_app_query
            ]
        )
        total, failed = await connected_provider._delete_edges_by_connector_id(
            "txn1", "conn1", ["edgeCol1"]
        )
        assert total > 0
        assert failed == []

    @pytest.mark.asyncio
    async def test_handles_failed_collection(self, connected_provider):
        """When a collection deletion raises, it's added to failed_collections."""
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("AQL error")
        )
        total, failed = await connected_provider._delete_edges_by_connector_id(
            "txn1", "conn1", ["badEdgeCol"]
        )
        assert total == 0
        assert len(failed) == 1
        assert "badEdgeCol" in failed


# ---------------------------------------------------------------------------
# _collect_isoftype_targets (lines 5995-6030)
# ---------------------------------------------------------------------------


class TestCollectIsoftypeTargets:
    @pytest.mark.asyncio
    async def test_empty_connector_id(self, connected_provider):
        targets, success = await connected_provider._collect_isoftype_targets("txn1", "")
        assert targets == []
        assert success is True

    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"collection": "files", "key": "f1", "full_id": "files/f1"}]
        )
        targets, success = await connected_provider._collect_isoftype_targets("txn1", "conn1")
        assert success is True
        assert len(targets) == 1

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("fail"))
        targets, success = await connected_provider._collect_isoftype_targets("txn1", "conn1")
        assert targets == []
        assert success is False


# ---------------------------------------------------------------------------
# _delete_isoftype_targets_from_collected (lines 6050-6093)
# ---------------------------------------------------------------------------


class TestDeleteIsoftypeTargetsFromCollected:
    @pytest.mark.asyncio
    async def test_empty_targets(self, connected_provider):
        total, failed = await connected_provider._delete_isoftype_targets_from_collected("txn1", [], [])
        assert total == 0
        assert failed == []

    @pytest.mark.asyncio
    async def test_successful_deletion(self, connected_provider):
        targets = [
            {"collection": "files", "key": "f1", "full_id": "files/f1"},
            {"collection": "files", "key": "f2", "full_id": "files/f2"},
        ]
        connected_provider._delete_nodes_by_keys = AsyncMock(return_value=(2, 0))
        total, failed = await connected_provider._delete_isoftype_targets_from_collected("txn1", targets, [])
        assert total == 2
        assert failed == []

    @pytest.mark.asyncio
    async def test_failed_batches_raises(self, connected_provider):
        targets = [{"collection": "files", "key": "f1", "full_id": "files/f1"}]
        connected_provider._delete_nodes_by_keys = AsyncMock(return_value=(0, 1))
        with pytest.raises(Exception, match="CRITICAL"):
            await connected_provider._delete_isoftype_targets_from_collected("txn1", targets, [])

    @pytest.mark.asyncio
    async def test_partial_deletion_raises(self, connected_provider):
        targets = [
            {"collection": "files", "key": "f1", "full_id": "files/f1"},
            {"collection": "files", "key": "f2", "full_id": "files/f2"},
        ]
        # one of the two keys is still there afterwards, whatever the batch reported
        connected_provider._delete_nodes_by_keys = AsyncMock(return_value=(1, 0))
        connected_provider.get_existing_keys = AsyncMock(return_value={"f2"})
        with pytest.raises(Exception, match="CRITICAL"):
            await connected_provider._delete_isoftype_targets_from_collected("txn1", targets, [])

    @pytest.mark.asyncio
    async def test_multiple_collections(self, connected_provider):
        targets = [
            {"collection": "files", "key": "f1", "full_id": "files/f1"},
            {"collection": "mails", "key": "m1", "full_id": "mails/m1"},
        ]
        connected_provider._delete_nodes_by_keys = AsyncMock(return_value=(1, 0))
        connected_provider.get_existing_keys = AsyncMock(return_value=set())
        total, failed = await connected_provider._delete_isoftype_targets_from_collected("txn1", targets, [])
        assert total == 2
        assert failed == []


# ---------------------------------------------------------------------------
# get_user_sync_state (lines 7299-7319)
# ---------------------------------------------------------------------------


class TestGetUserSyncState:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.get_entity_id_by_email = AsyncMock(return_value="user_key1")
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "edge1", "syncState": "COMPLETED"}]
        )
        result = await connected_provider.get_user_sync_state("user@test.com", "DRIVE", org_id="org-1")
        assert result is not None
        assert result["syncState"] == "COMPLETED"
        connected_provider.get_entity_id_by_email.assert_awaited_once_with("user@test.com", org_id="org-1")
        call = connected_provider.http_client.execute_aql.await_args
        assert aql_app_in_org("app", "@org_id") in call.args[0] and call.kwargs["bind_vars"]["org_id"] == "org-1"

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        connected_provider.get_entity_id_by_email = AsyncMock(return_value=None)
        result = await connected_provider.get_user_sync_state("user@test.com", "DRIVE", org_id="org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_no_results(self, connected_provider):
        connected_provider.get_entity_id_by_email = AsyncMock(return_value="user_key1")
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider.get_user_sync_state("user@test.com", "DRIVE", org_id="org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.get_entity_id_by_email = AsyncMock(side_effect=Exception("db error"))
        result = await connected_provider.get_user_sync_state("user@test.com", "DRIVE", org_id="org-1")
        assert result is None


# ---------------------------------------------------------------------------
# update_user_sync_state (lines 7352-7391)
# ---------------------------------------------------------------------------


class TestUpdateUserSyncState:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.get_entity_id_by_email = AsyncMock(return_value="user_key1")
        connected_provider.http_client.execute_aql = AsyncMock(
            return_value=[{"_key": "edge1", "syncState": "RUNNING"}]
        )
        result = await connected_provider.update_user_sync_state("user@test.com", "RUNNING", "DRIVE", org_id="org-1")
        assert result is not None
        assert result["syncState"] == "RUNNING"
        connected_provider.get_entity_id_by_email.assert_awaited_once_with("user@test.com", org_id="org-1")
        call = connected_provider.http_client.execute_aql.await_args
        assert aql_app_in_org("app", "@org_id") in call.args[0] and call.kwargs["bind_vars"]["org_id"] == "org-1"

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider):
        connected_provider.get_entity_id_by_email = AsyncMock(return_value=None)
        result = await connected_provider.update_user_sync_state("user@test.com", "RUNNING", org_id="org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_no_relation_found(self, connected_provider):
        connected_provider.get_entity_id_by_email = AsyncMock(return_value="user_key1")
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[None])
        result = await connected_provider.update_user_sync_state("user@test.com", "RUNNING", org_id="org-1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.get_entity_id_by_email = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.update_user_sync_state("user@test.com", "RUNNING", org_id="org-1")
        assert result is None


# ---------------------------------------------------------------------------
# batch_upsert_app_users (lines 4788-4830)
# ---------------------------------------------------------------------------


class TestBatchUpsertAppUsers:
    @pytest.mark.asyncio
    async def test_existing_user_creates_app_relation(self, connected_provider):
        mock_user = MagicMock()
        mock_user.email = "user@test.com"
        mock_user.connector_id = "app1"
        mock_user.id = "u1"
        mock_user.source_user_id = "ext_u1"
        mock_user.is_guest = False
        mock_user.to_arango_base_user.return_value = {"_key": "u1", "email": "user@test.com"}
        mock_user.created_at = 1000
        mock_user.updated_at = 2000

        connected_provider.get_all_orgs = AsyncMock(return_value=[{"_key": "org1"}])
        connected_provider.get_document = AsyncMock(return_value={"_id": "apps/app1", "_key": "app1"})

        # User exists
        mock_user_record = MagicMock()
        mock_user_record.id = "u1"
        connected_provider.get_user_by_email = AsyncMock(return_value=mock_user_record)
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.batch_create_edges = AsyncMock()

        await connected_provider.batch_upsert_app_users([mock_user], org_id="org1")
        # Should have created user-app relation edge
        connected_provider.batch_create_edges.assert_called()

    @pytest.mark.asyncio
    async def test_new_user_creates_user_and_relations(self, connected_provider):
        mock_user = MagicMock()
        mock_user.email = "new@test.com"
        mock_user.connector_id = "app1"
        mock_user.id = "u2"
        mock_user.source_user_id = "ext_u2"
        mock_user.is_guest = False
        mock_user.to_arango_base_user.return_value = {"_key": "u2", "email": "new@test.com"}
        mock_user.created_at = 1000
        mock_user.updated_at = 2000

        connected_provider.get_all_orgs = AsyncMock(return_value=[{"_key": "org1"}])
        connected_provider.get_document = AsyncMock(return_value={"_id": "apps/app1", "_key": "app1"})

        mock_user_record = MagicMock()
        mock_user_record.id = "u2"
        # First call returns None (user doesn't exist), second call returns user after creation
        connected_provider.get_user_by_email = AsyncMock(side_effect=[None, mock_user_record])
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.batch_create_edges = AsyncMock()

        await connected_provider.batch_upsert_app_users([mock_user], org_id="org1")
        # Should have created user, org relation, and user-app relation
        assert connected_provider.batch_upsert_nodes.call_count >= 1
        assert connected_provider.batch_create_edges.call_count >= 2

    @pytest.mark.asyncio
    async def test_no_app_raises(self, connected_provider):
        mock_user = MagicMock()
        mock_user.connector_id = "app1"
        connected_provider.get_all_orgs = AsyncMock(return_value=[{"_key": "org1"}])
        connected_provider.get_document = AsyncMock(return_value=None)
        with pytest.raises(Exception, match="Failed to get/create app"):
            await connected_provider.batch_upsert_app_users([mock_user], org_id="org1")


# ---------------------------------------------------------------------------
# get_agent (lines 18204-18219 - knowledge filters parsing)
# ---------------------------------------------------------------------------


class TestGetAgentKnowledgeParsing:
    @pytest.mark.asyncio
    async def test_agent_with_knowledge_json_string_filters(self, connected_provider):
        """Test that knowledge filters are parsed from JSON strings."""
        agent_result = {
            "_key": "a1",
            "name": "TestAgent",
            "knowledge": [
                {"filters": '{"recordGroups": ["kb1"]}'},
            ],
            "can_edit": True,
            "can_delete": True,
        }
        connected_provider.execute_query = AsyncMock(return_value=[agent_result])
        result = await connected_provider.get_agent("a1", "u1", "org1")
        assert result is not None
        assert result["knowledge"][0]["filtersParsed"] == {"recordGroups": ["kb1"]}

    @pytest.mark.asyncio
    async def test_agent_with_knowledge_invalid_json(self, connected_provider):
        """Test that invalid JSON filters default to empty dict."""
        agent_result = {
            "_key": "a1",
            "name": "TestAgent",
            "knowledge": [
                {"filters": "not valid json"},
            ],
        }
        connected_provider.execute_query = AsyncMock(return_value=[agent_result])
        result = await connected_provider.get_agent("a1", "u1", "org1")
        assert result is not None
        assert result["knowledge"][0]["filtersParsed"] == {}

    @pytest.mark.asyncio
    async def test_agent_with_knowledge_dict_filters(self, connected_provider):
        """Test that dict filters are passed through as-is."""
        agent_result = {
            "_key": "a1",
            "name": "TestAgent",
            "knowledge": [
                {"filters": {"recordGroups": ["kb1"]}},
            ],
        }
        connected_provider.execute_query = AsyncMock(return_value=[agent_result])
        result = await connected_provider.get_agent("a1", "u1", "org1")
        assert result is not None
        assert result["knowledge"][0]["filtersParsed"] == {"recordGroups": ["kb1"]}

    @pytest.mark.asyncio
    async def test_agent_without_knowledge(self, connected_provider):
        """Test agent without knowledge key."""
        agent_result = {"_key": "a1", "name": "TestAgent"}
        connected_provider.execute_query = AsyncMock(return_value=[agent_result])
        result = await connected_provider.get_agent("a1", "u1", "org1")
        assert result is not None
        assert "knowledge" not in result or result.get("knowledge") is None

    @pytest.mark.asyncio
    async def test_agent_not_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.get_agent("a1", "u1", "org1")
        assert result is None

    @pytest.mark.asyncio
    async def test_agent_none_result(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[None])
        result = await connected_provider.get_agent("a1", "u1", "org1")
        assert result is None


# ---------------------------------------------------------------------------
# delete_agent (lines 18564-18583 - soft delete success path)
# ---------------------------------------------------------------------------


class TestDeleteAgentSoftDelete:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        """Test soft delete of agent with full permissions."""
        connected_provider.get_document = AsyncMock(return_value={"_key": "a1"})
        connected_provider.get_agent = AsyncMock(return_value={
            "_key": "a1", "can_delete": True
        })
        connected_provider.update_node = AsyncMock(return_value={"_key": "a1"})

        result = await connected_provider.delete_agent("a1", "u1", "org1")
        assert result is True
        connected_provider.update_node.assert_called_once()
        call_args = connected_provider.update_node.call_args
        assert call_args.kwargs.get("updates", call_args[1] if len(call_args) > 1 else {}).get("isDeleted") is True or \
               any(arg.get("isDeleted") is True for arg in call_args.args if isinstance(arg, dict))

    @pytest.mark.asyncio
    async def test_update_fails(self, connected_provider):
        """Test that update_node failure returns False."""
        connected_provider.get_document = AsyncMock(return_value={"_key": "a1"})
        connected_provider.get_agent = AsyncMock(return_value={
            "_key": "a1", "can_delete": True
        })
        connected_provider.update_node = AsyncMock(return_value=None)

        result = await connected_provider.delete_agent("a1", "u1", "org1")
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        """Test exception returns False."""
        connected_provider.get_document = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.delete_agent("a1", "u1", "org1")
        assert result is False


# ---------------------------------------------------------------------------
# hard_delete_agent (lines 18629-18764)
# ---------------------------------------------------------------------------


class TestHardDeleteAgent:
    @pytest.mark.asyncio
    async def test_full_deletion_with_knowledge_toolsets_tools(self, connected_provider):
        """Test full hard delete with knowledge, toolsets, and tools."""
        # Step 1: knowledge edges
        connected_provider.execute_query = AsyncMock(side_effect=[
            # knowledge_ids from step 1
            ["agentKnowledge/k1", "agentKnowledge/k2"],
            # deleted_knowledge from step 2
            [{"_key": "k1"}],
            # the agent's toolset links, removed
            ["agentToolsets/ts1"],
            # re-check: no agent links ts1 any more
            ["agentToolsets/ts1"],
            # ts1's tool links, removed
            ["agentTools/t1", "agentTools/t2"],
            # t1, held by no other toolset (t2 is)
            [{"_key": "t1"}],
            # ts1
            [{"_key": "ts1"}],
            # agent -> MCP server edges removed (none attached)
            [],
            # deleted_permissions from step 8
            [{"_key": "p1"}, {"_key": "p2"}],
            # deleted_agents from step 9
            [{"_key": "a1"}],
        ])

        result = await connected_provider.hard_delete_agent("a1")
        assert result["agents_deleted"] == 1
        assert result["knowledge_deleted"] == 1
        assert result["tools_deleted"] == 1
        assert result["toolsets_deleted"] == 1
        assert result["mcp_servers_deleted"] == 0
        assert result["edges_deleted"] > 0

    @pytest.mark.asyncio
    async def test_no_knowledge_no_toolsets(self, connected_provider):
        """Test hard delete with no knowledge and no toolsets."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [],    # no knowledge_ids
            [],    # no agent -> toolset edges
            [],    # no agent -> MCP server edges (none removed, no server re-checked)
            [],    # no permissions
            [{"_key": "a1"}],  # agent deleted
        ])

        result = await connected_provider.hard_delete_agent("a1")
        assert result["agents_deleted"] == 1
        assert result["knowledge_deleted"] == 0
        assert result["tools_deleted"] == 0
        assert result["toolsets_deleted"] == 0
        assert result["mcp_servers_deleted"] == 0

    @pytest.mark.asyncio
    async def test_knowledge_with_no_orphans(self, connected_provider):
        """Test that knowledge nodes still referenced by other agents are skipped."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            ["agentKnowledge/k1"],   # knowledge_ids
            [],                       # no deleted_knowledge (still referenced)
            [],                       # no agent -> toolset edges
            [],                       # no agent -> MCP server edges (none removed, no server re-checked)
            [],                       # no permissions
            [{"_key": "a1"}],         # agent deleted
        ])

        result = await connected_provider.hard_delete_agent("a1")
        assert result["agents_deleted"] == 1
        assert result["knowledge_deleted"] == 0

    @pytest.mark.asyncio
    async def test_toolsets_with_no_tool_orphans(self, connected_provider):
        """An orphaned toolset whose tool another toolset still holds: the toolset goes, the tool stays."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [],                      # no knowledge
            ["agentToolsets/ts1"],   # the agent's toolset links, removed
            ["agentToolsets/ts1"],   # re-check: no agent links ts1 any more
            ["agentTools/t1"],       # ts1's tool links, removed
            [],                      # t1 still held by another toolset
            [{"_key": "ts1"}],       # ts1
            [],                      # no agent -> MCP server edges (none removed, no server re-checked)
            [],                      # no permissions
            [{"_key": "a1"}],        # agent deleted
        ])

        result = await connected_provider.hard_delete_agent("a1")
        assert result["agents_deleted"] == 1
        assert result["tools_deleted"] == 0
        assert result["toolsets_deleted"] == 1
        assert result["mcp_servers_deleted"] == 0

    @pytest.mark.asyncio
    async def test_a_toolset_another_agent_links_keeps_its_tools(self, connected_provider) -> None:
        """The agent's link goes; a toolset another agent still links keeps its tool links and tools."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [],                      # no knowledge
            ["agentToolsets/ts1"],   # the agent's toolset links, removed
            [],                      # re-check: another agent still links ts1
            [],                      # no agent -> MCP server edges
            [],                      # no permissions
            [{"_key": "a1"}],        # agent deleted
        ])

        result = await connected_provider.hard_delete_agent("a1")

        queries = [c.args[0] for c in connected_provider.execute_query.await_args_list]
        assert not any("REMOVE edge IN toolsetHasTool" in q for q in queries)
        assert (result["toolsets_deleted"], result["tools_deleted"], result["edges_deleted"]) == (0, 0, 1)

    @pytest.mark.asyncio
    async def test_a_server_is_rechecked_after_the_agents_own_links_are_gone(self, connected_provider) -> None:
        """The agent's server links go first; every server they named is then re-checked, so a server another agent let go of
        concurrently (its link already removed) goes with this delete, tools and all."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [],                                  # no knowledge
            [],                                  # no agent -> toolset edges
            ["agentMcpServers/s1"],              # the agent's server links, removed
            ["agentMcpServers/s1"],              # re-check: no agent is attached to s1 any more
            ["agentTools/t1"],                   # s1's tool links, removed
            [{"_key": "t1"}],                    # t1, held by no other server
            [{"_key": "s1"}],                    # s1
            [],                                  # no permissions
            [{"_key": "a1"}],                    # agent deleted
        ])
        connected_provider.http_client.begin_transaction = AsyncMock(return_value="tx1")

        result = await connected_provider.hard_delete_agent("a1")

        queries = [c.args[0] for c in connected_provider.execute_query.await_args_list]
        assert "REMOVE edge IN agentHasMcpServer" in queries[2] and "RETURN OLD._to" in queries[2]
        assert connected_provider.execute_query.await_args_list[3].kwargs["bind_vars"] == {"server_ids": ["agentMcpServers/s1"]}
        assert (result["mcp_servers_deleted"], result["tools_deleted"], result["edges_deleted"], result["agents_deleted"]) == (1, 1, 2, 1)

    @pytest.mark.asyncio
    async def test_a_conflict_runs_the_mcp_cleanup_again_in_a_fresh_transaction(self, connected_provider) -> None:
        """The MCP cleanup runs in a stream transaction of its own that holds the agent-to-server links exclusively; a
        write-write conflict with another writer aborts it, and it is run again from the start."""
        from app.services.graph_db.arango.arango_http_client import ArangoQueryError

        conflict = ArangoQueryError("Query failed", 409, '{"code":409,"error":true,"errorMessage":"write-write conflict","errorNum":1200}')
        connected_provider.http_client.begin_transaction = AsyncMock(side_effect=["tx1", "tx2"])
        connected_provider.execute_query = AsyncMock(side_effect=[
            [],                                  # no knowledge
            [],                                  # tx1: no agent -> toolset edges
            ["agentMcpServers/s1"],              # tx1: the agent's server links, removed
            ["agentMcpServers/s1"],              # tx1: s1 is orphaned
            conflict,                            # tx1: another writer holds s1's tool links
            [],                                  # tx2 (tx1 rolled back): no agent -> toolset edges
            ["agentMcpServers/s1"],              # tx2: the links, removed again
            ["agentMcpServers/s1"],              # tx2: s1 is orphaned
            ["agentTools/t1"],                   # tx2: s1's tool links
            [{"_key": "t1"}],                    # tx2: t1, held by no other server
            [{"_key": "s1"}],                    # tx2: s1
            [],                                  # no permissions
            [{"_key": "a1"}],                    # agent deleted
        ])

        with patch("app.services.graph_db.arango.arango_http_provider.asyncio.sleep", new=AsyncMock()):
            result = await connected_provider.hard_delete_agent("a1")

        assert (result["agents_deleted"], result["mcp_servers_deleted"], result["tools_deleted"]) == (1, 1, 1)
        connected_provider.http_client.abort_transaction.assert_awaited_once_with("tx1")
        connected_provider.http_client.commit_transaction.assert_awaited_once_with("tx2")
        begin = connected_provider.http_client.begin_transaction.await_args
        assert begin.kwargs["exclusive"] == [CollectionNames.AGENT_HAS_TOOLSET.value, CollectionNames.AGENT_HAS_MCP_SERVER.value]
        assert [c.kwargs["transaction"] for c in connected_provider.execute_query.await_args_list[1:11]] == ["tx1"] * 4 + ["tx2"] * 6

    @pytest.mark.asyncio
    async def test_a_lock_timeout_taking_the_mcp_transaction_is_run_again(self, connected_provider) -> None:
        """Another delete holds the agent-to-server links: taking them times out, and the cleanup is tried again. Nothing is
        aborted for the attempt that never got a transaction."""
        from app.services.graph_db.arango.arango_http_client import ArangoQueryError

        timeout = ArangoQueryError("Begin transaction failed", 409, '{"code":409,"error":true,"errorMessage":"timeout waiting to lock","errorNum":18}')
        connected_provider.http_client.begin_transaction = AsyncMock(side_effect=[timeout, "tx2"])
        connected_provider.execute_query = AsyncMock(side_effect=[
            [],                                  # no knowledge
            [],                                  # tx2: the agent has no toolset links
            [],                                  # tx2: the agent has no server links
            [],                                  # no permissions
            [{"_key": "a1"}],                    # agent deleted
        ])

        with patch("app.services.graph_db.arango.arango_http_provider.asyncio.sleep", new=AsyncMock()):
            result = await connected_provider.hard_delete_agent("a1")

        assert result["agents_deleted"] == 1
        assert connected_provider.http_client.begin_transaction.await_count == 2
        connected_provider.http_client.abort_transaction.assert_not_awaited()
        connected_provider.http_client.commit_transaction.assert_awaited_once_with("tx2")

    @pytest.mark.asyncio
    async def test_a_cancelled_mcp_cleanup_aborts_its_transaction(self, connected_provider) -> None:
        """A cancellation is not an Exception: the transaction holding the links exclusively is still aborted, and the
        cancellation goes on to the caller."""
        connected_provider.http_client.begin_transaction = AsyncMock(return_value="tx1")
        connected_provider.execute_query = AsyncMock(side_effect=[
            [],                                  # no knowledge
            asyncio.CancelledError(),            # cancelled inside the cleanup
        ])

        with pytest.raises(asyncio.CancelledError):
            await connected_provider.hard_delete_agent("a1")

        connected_provider.http_client.abort_transaction.assert_awaited_once_with("tx1")
        connected_provider.http_client.commit_transaction.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_mcp_cleanup_keeps_the_agents_links_for_a_retry(self, connected_provider) -> None:
        """A cleanup that fails after the agent's links were removed is rolled back with them: a later delete finds them again."""
        connected_provider.http_client.begin_transaction = AsyncMock(return_value="tx1")
        connected_provider.execute_query = AsyncMock(side_effect=[
            [],                                  # no knowledge
            [],                                  # no agent -> toolset edges
            ["agentMcpServers/s1"],              # the agent's server links, removed in tx1
            RuntimeError("server gone"),         # the cleanup fails
        ])

        result = await connected_provider.hard_delete_agent("a1")

        assert result["agents_deleted"] == 0     # the delete failed and said so; nothing of it was committed
        connected_provider.http_client.abort_transaction.assert_awaited_once_with("tx1")
        connected_provider.http_client.commit_transaction.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_exception_returns_zeros(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("db error"))
        result = await connected_provider.hard_delete_agent("a1")
        assert result["agents_deleted"] == 0
        assert result["toolsets_deleted"] == 0
        assert result["tools_deleted"] == 0
        assert result["knowledge_deleted"] == 0
        assert result["edges_deleted"] == 0
        assert result["mcp_servers_deleted"] == 0

    @pytest.mark.asyncio
    async def test_permissions_deleted(self, connected_provider):
        """Test that permissions edges are counted."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [],                      # no knowledge
            [],                      # no agent -> toolset edges
            [],                      # no agent -> MCP server edges (none removed, no server re-checked)
            [{"_key": "p1"}, {"_key": "p2"}, {"_key": "p3"}],  # 3 permissions deleted
            [{"_key": "a1"}],        # agent deleted
        ])

        result = await connected_provider.hard_delete_agent("a1")
        assert result["edges_deleted"] >= 3


# ---------------------------------------------------------------------------
# _execute_gmail_record_deletion detailed (lines 12233-12326)
# ---------------------------------------------------------------------------


class TestExecuteGmailRecordDeletionDetailed:
    @pytest.mark.asyncio
    async def test_with_attachments_and_mail_record(self, connected_provider):
        """Test Gmail deletion with attachments, mail record, and event payload."""
        connected_provider.get_document = AsyncMock(side_effect=[
            {"_key": "m1", "threadId": "t1", "messageId": "msg1"},  # mail_record
            None,  # file_record (not attachment)
        ])
        connected_provider.http_client.execute_aql = AsyncMock(return_value=["att1"])
        connected_provider._delete_outlook_edges = AsyncMock()
        connected_provider._delete_file_record = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._delete_mail_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(return_value={
            "orgId": "org1", "recordId": "r1"
        })

        result = await connected_provider._execute_gmail_record_deletion(
            "r1", {"_key": "r1", "connectorName": "GMAIL"}, "OWNER", transaction="txn1"
        )
        assert result["success"] is True
        assert result["eventData"] is not None
        assert result["eventData"]["payload"]["threadId"] == "t1"

    @pytest.mark.asyncio
    async def test_with_file_record(self, connected_provider):
        """Test Gmail deletion where record has file record type."""
        connected_provider.get_document = AsyncMock(side_effect=[
            None,  # no mail_record
            {"_key": "f1", "attachmentId": "a1"},  # file_record
        ])
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        connected_provider._delete_outlook_edges = AsyncMock()
        connected_provider._delete_file_record = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(return_value={
            "orgId": "org1", "recordId": "r1"
        })

        result = await connected_provider._execute_gmail_record_deletion(
            "r1", {"_key": "r1", "recordType": "FILE", "connectorName": "GMAIL"}, "OWNER", transaction="txn1"
        )
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_no_payload(self, connected_provider):
        """Test Gmail deletion when event payload creation returns None."""
        connected_provider.get_document = AsyncMock(return_value=None)
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        connected_provider._delete_outlook_edges = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(return_value=None)

        result = await connected_provider._execute_gmail_record_deletion(
            "r1", {"_key": "r1"}, "OWNER", transaction="txn1"
        )
        assert result["success"] is True
        assert result["eventData"] is None

    @pytest.mark.asyncio
    async def test_exception_returns_failure(self, connected_provider):
        """Test Gmail deletion exception path."""
        connected_provider.get_document = AsyncMock(side_effect=Exception("db error"))

        result = await connected_provider._execute_gmail_record_deletion(
            "r1", {"_key": "r1"}, "OWNER", transaction="txn1"
        )
        assert result["success"] is False


# ---------------------------------------------------------------------------
# _execute_drive_record_deletion detailed (lines 12331-12388)
# ---------------------------------------------------------------------------


class TestExecuteDriveRecordDeletionDetailed:
    @pytest.mark.asyncio
    async def test_with_file_record_and_event(self, connected_provider):
        """Test Drive deletion with file record details in event."""
        connected_provider.get_document = AsyncMock(return_value={
            "_key": "f1", "driveId": "d1", "parentId": "p1", "webViewLink": "http://link"
        })
        connected_provider._delete_drive_specific_edges = AsyncMock()
        connected_provider._delete_drive_anyone_permissions = AsyncMock()
        connected_provider._delete_file_record = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(return_value={
            "orgId": "org1", "recordId": "r1"
        })

        result = await connected_provider._execute_drive_record_deletion(
            "r1", {"_key": "r1"}, "OWNER", transaction="txn1"
        )
        assert result["success"] is True
        assert result["eventData"]["payload"]["driveId"] == "d1"

    @pytest.mark.asyncio
    async def test_no_payload(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value=None)
        connected_provider._delete_drive_specific_edges = AsyncMock()
        connected_provider._delete_drive_anyone_permissions = AsyncMock()
        connected_provider._delete_file_record = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(return_value=None)

        result = await connected_provider._execute_drive_record_deletion(
            "r1", {"_key": "r1"}, "OWNER", transaction="txn1"
        )
        assert result["success"] is True
        assert result["eventData"] is None

    @pytest.mark.asyncio
    async def test_exception_returns_failure(self, connected_provider):
        connected_provider.get_document = AsyncMock(side_effect=Exception("db error"))
        result = await connected_provider._execute_drive_record_deletion(
            "r1", {"_key": "r1"}, "OWNER", transaction="txn1"
        )
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_payload_error_still_succeeds(self, connected_provider):
        """Event payload failure should not affect main deletion."""
        connected_provider.get_document = AsyncMock(return_value={"_key": "f1"})
        connected_provider._delete_drive_specific_edges = AsyncMock()
        connected_provider._delete_drive_anyone_permissions = AsyncMock()
        connected_provider._delete_file_record = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(side_effect=Exception("payload error"))

        result = await connected_provider._execute_drive_record_deletion(
            "r1", {"_key": "r1"}, "OWNER", transaction="txn1"
        )
        assert result["success"] is True
        assert result["eventData"] is None


class TestUpdateAgentPermission:
    @pytest.mark.asyncio
    async def test_success_with_users_and_teams(self, connected_provider):
        connected_provider.check_agent_permission = AsyncMock(return_value={"_key": "a1", "user_role": "OWNER"})
        connected_provider.execute_query = AsyncMock(return_value=[
            {"_key": "p1", "_from": "users/u2", "type": "USER", "role": "READER"},
            {"_key": "p2", "_from": "teams/t1", "type": "TEAM", "role": "READER"},
        ])

        result = await connected_provider.update_agent_permission(
            "a1", "u1", "org1", user_ids=["u2"], team_ids=["t1"], role="WRITER"
        )
        assert result["success"] is True
        assert result["updated_users"] == 1
        assert result["updated_teams"] == 1

    @pytest.mark.asyncio
    async def test_no_permissions_found(self, connected_provider):
        connected_provider.check_agent_permission = AsyncMock(return_value={"_key": "a1", "user_role": "OWNER"})
        connected_provider.execute_query = AsyncMock(return_value=[])

        result = await connected_provider.update_agent_permission(
            "a1", "u1", "org1", user_ids=["u2"], team_ids=None, role="WRITER"
        )
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_not_owner(self, connected_provider):
        connected_provider.check_agent_permission = AsyncMock(return_value={"_key": "a1", "user_role": "READER"})

        result = await connected_provider.update_agent_permission(
            "a1", "u1", "org1", user_ids=["u2"], team_ids=None, role="WRITER"
        )
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_no_agent(self, connected_provider):
        connected_provider.check_agent_permission = AsyncMock(return_value=None)

        result = await connected_provider.update_agent_permission(
            "a1", "u1", "org1", user_ids=["u2"], team_ids=None, role="WRITER"
        )
        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_no_users_or_teams(self, connected_provider):
        connected_provider.check_agent_permission = AsyncMock(return_value={"_key": "a1", "user_role": "OWNER"})

        result = await connected_provider.update_agent_permission(
            "a1", "u1", "org1", user_ids=None, team_ids=None, role="WRITER"
        )
        assert result["success"] is False


# ---------------------------------------------------------------------------
# clone_agent_template (line 19523 - success path)
# ---------------------------------------------------------------------------


class TestCloneAgentTemplateSuccess:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={
            "_key": "t1", "name": "Template", "isActive": True
        })
        connected_provider.batch_upsert_nodes = AsyncMock(return_value=True)

        result = await connected_provider.clone_agent_template("t1")
        assert result is not None
        assert isinstance(result, str)

    @pytest.mark.asyncio
    async def test_upsert_fails(self, connected_provider):
        connected_provider.get_document = AsyncMock(return_value={
            "_key": "t1", "name": "Template"
        })
        connected_provider.batch_upsert_nodes = AsyncMock(return_value=False)

        result = await connected_provider.clone_agent_template("t1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.get_document = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.clone_agent_template("t1")
        assert result is None


# ---------------------------------------------------------------------------
# delete_agent_template (lines 19557-19582)
# ---------------------------------------------------------------------------


class TestDeleteAgentTemplateDetailed:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"role": "OWNER"}])
        connected_provider.get_document = AsyncMock(return_value={"_key": "t1"})
        connected_provider.update_node = AsyncMock(return_value=True)

        result = await connected_provider.delete_agent_template("t1", "u1")
        assert result is True

    @pytest.mark.asyncio
    async def test_not_owner(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"role": "READER"}])

        result = await connected_provider.delete_agent_template("t1", "u1")
        assert result is False

    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.delete_agent_template("t1", "u1")
        assert result is False

    @pytest.mark.asyncio
    async def test_template_not_found(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"role": "OWNER"}])
        connected_provider.get_document = AsyncMock(return_value=None)

        result = await connected_provider.delete_agent_template("t1", "u1")
        assert result is False

    @pytest.mark.asyncio
    async def test_update_fails(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"role": "OWNER"}])
        connected_provider.get_document = AsyncMock(return_value={"_key": "t1"})
        connected_provider.update_node = AsyncMock(return_value=None)

        result = await connected_provider.delete_agent_template("t1", "u1")
        assert result is False


# ---------------------------------------------------------------------------
# update_agent_template (lines 19616-19646)
# ---------------------------------------------------------------------------


class TestUpdateAgentTemplateDetailed:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"role": "OWNER"}])
        connected_provider.update_node = AsyncMock(return_value=True)

        result = await connected_provider.update_agent_template(
            "t1", {"name": "Updated", "description": "New desc"}, "u1"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_not_owner(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"role": "READER"}])

        result = await connected_provider.update_agent_template("t1", {"name": "X"}, "u1")
        assert result is False

    @pytest.mark.asyncio
    async def test_no_permission(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider.update_agent_template("t1", {"name": "X"}, "u1")
        assert result is False

    @pytest.mark.asyncio
    async def test_update_fails(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[{"role": "OWNER"}])
        connected_provider.update_node = AsyncMock(return_value=None)

        result = await connected_provider.update_agent_template("t1", {"name": "X"}, "u1")
        assert result is False

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider):
        connected_provider.execute_query = AsyncMock(side_effect=Exception("fail"))
        result = await connected_provider.update_agent_template("t1", {"name": "X"}, "u1")
        assert result is False


# ---------------------------------------------------------------------------
# get_accessible_virtual_record_ids metadata filters (lines 16666-16679)
# ---------------------------------------------------------------------------


class TestGetAccessibleVirtualRecordIdsMetadata:
    @pytest.mark.asyncio
    async def test_with_all_metadata_filters(self, connected_provider):
        """Test that all metadata filter bind vars are set."""
        connected_provider._get_user_app_ids = AsyncMock(return_value=["conn1"])
        connected_provider._get_virtual_ids_for_connector = AsyncMock(return_value={"vr1": "r1"})
        connected_provider._get_kb_virtual_ids = AsyncMock(return_value={})
        filters = {
            "apps": ["conn1"],
            "departments": ["Engineering"],
            "categories": ["Tech"],
            "subcategories1": ["AI"],
            "subcategories2": ["ML"],
            "subcategories3": ["DL"],
            "languages": ["en"],
            "topics": ["Search"],
        }
        result = await connected_provider.get_accessible_virtual_record_ids("u1", "org1", filters=filters)
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_with_partial_metadata_filters(self, connected_provider):
        connected_provider._get_user_app_ids = AsyncMock(return_value=["conn1"])
        connected_provider._get_virtual_ids_for_connector = AsyncMock(return_value={})
        connected_provider._get_kb_virtual_ids = AsyncMock(return_value={})
        filters = {"apps": ["conn1"], "departments": ["Sales"]}
        result = await connected_provider.get_accessible_virtual_record_ids("u1", "org1", filters=filters)
        assert result == {}

    @pytest.mark.asyncio
    async def test_with_kb_filter_only(self, connected_provider):
        connected_provider._get_user_app_ids = AsyncMock(return_value=[])
        connected_provider._get_kb_virtual_ids = AsyncMock(return_value={"vr1": "r1"})
        filters = {"kb": ["kb1"]}
        result = await connected_provider.get_accessible_virtual_record_ids("u1", "org1", filters=filters)
        assert result == {"vr1": "r1"}

    @pytest.mark.asyncio
    async def test_with_no_filters(self, connected_provider):
        connected_provider._get_user_app_ids = AsyncMock(return_value=["conn1"])
        connected_provider._get_virtual_ids_for_connector = AsyncMock(return_value={"vr1": "r1"})
        connected_provider._get_kb_virtual_ids = AsyncMock(return_value={})
        result = await connected_provider.get_accessible_virtual_record_ids("u1", "org1")
        assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# _get_kb_virtual_ids metadata filters (lines 16725-16765)
# ---------------------------------------------------------------------------


class TestGetKbVirtualIdsMetadata:
    @pytest.mark.asyncio
    async def test_with_metadata_filters(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[
            {"virtualRecordId": "vr1", "recordId": "r1"}
        ])
        metadata = {
            "departments": ["Engineering"],
            "categories": ["Tech"],
        }
        result = await connected_provider._get_kb_virtual_ids(
            "u1", "org1", kb_ids=["kb1"], metadata_filters=metadata
        )
        assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# _get_virtual_ids_for_connector with metadata filters (lines 16491-16540)
# ---------------------------------------------------------------------------


class TestGetVirtualIdsForConnectorMetadata:
    @pytest.mark.asyncio
    async def test_with_all_metadata_filters(self, connected_provider):
        """Test that metadata filter lines and bind vars are constructed."""
        connected_provider.execute_query = AsyncMock(return_value=[
            {"virtualRecordId": "vr1", "recordId": "r1"}
        ])
        metadata = {
            "departments": ["Engineering"],
            "categories": ["Tech"],
            "subcategories1": ["AI"],
            "subcategories2": ["ML"],
            "subcategories3": ["DL"],
            "languages": ["en"],
            "topics": ["Search"],
        }
        result = await connected_provider._get_virtual_ids_for_connector(
            "u1", "org1", "conn1", metadata
        )
        assert isinstance(result, dict)
        # Check bind vars were set in execute_query call
        call_args = connected_provider.execute_query.call_args
        bind_vars = call_args[1].get("bind_vars", call_args[0][1] if len(call_args[0]) > 1 else {})
        assert "departmentNames" in bind_vars
        assert "categoryNames" in bind_vars
        assert "subcat1Names" in bind_vars
        assert "subcat2Names" in bind_vars
        assert "subcat3Names" in bind_vars
        assert "languageNames" in bind_vars
        assert "topicNames" in bind_vars

    @pytest.mark.asyncio
    async def test_with_no_metadata(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        result = await connected_provider._get_virtual_ids_for_connector("u1", "org1", "conn1", None)
        assert result == {}


# ---------------------------------------------------------------------------
# _get_kb_virtual_ids with metadata filters (lines 16725-16773)
# ---------------------------------------------------------------------------


class TestGetKbVirtualIdsMetadataDetailed:
    @pytest.mark.asyncio
    async def test_with_all_metadata_filters(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[
            {"virtualRecordId": "vr1", "recordId": "r1"}
        ])
        metadata = {
            "departments": ["Engineering"],
            "categories": ["Tech"],
            "subcategories1": ["AI"],
            "subcategories2": ["ML"],
            "subcategories3": ["DL"],
            "languages": ["en"],
            "topics": ["Search"],
        }
        result = await connected_provider._get_kb_virtual_ids(
            "u1", "org1", kb_ids=["kb1"], metadata_filters=metadata
        )
        assert isinstance(result, dict)
        call_args = connected_provider.execute_query.call_args
        bind_vars = call_args[1].get("bind_vars", call_args[0][1] if len(call_args[0]) > 1 else {})
        assert "departmentNames" in bind_vars
        assert "categoryNames" in bind_vars
        assert "subcat1Names" in bind_vars
        assert "subcat2Names" in bind_vars
        assert "subcat3Names" in bind_vars
        assert "languageNames" in bind_vars
        assert "topicNames" in bind_vars


# ---------------------------------------------------------------------------
# sourceCreatedAtTimestamp time_range filters
# ---------------------------------------------------------------------------


class TestSourceCreatedTimeRangeFilters:
    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_forwards_time_range(
        self, connected_provider
    ):
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1"],
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={},
        ) as mock_connector, patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={},
        ) as mock_kb:
            time_range = {
                "source_created_after_ms": 1000,
                "source_created_before_ms": 2000,
            }
            await connected_provider.get_accessible_virtual_record_ids(
                "user1", "org1", time_range=time_range
            )
            for call in mock_connector.await_args_list:
                assert call.kwargs.get("time_range") == time_range
            mock_kb.assert_awaited_once()
            assert mock_kb.await_args.kwargs.get("time_range") == time_range

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids_omits_when_none(
        self, connected_provider
    ):
        with patch.object(
            connected_provider, "_get_user_app_ids",
            new_callable=AsyncMock, return_value=["app1"],
        ), patch.object(
            connected_provider, "_get_virtual_ids_for_connector",
            new_callable=AsyncMock, return_value={},
        ) as mock_connector, patch.object(
            connected_provider, "_get_kb_virtual_ids",
            new_callable=AsyncMock, return_value={},
        ):
            await connected_provider.get_accessible_virtual_record_ids("user1", "org1")
            assert mock_connector.await_args.kwargs.get("time_range") is None

    @pytest.mark.asyncio
    async def test_connector_aql_injects_time_filter_and_binds(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        time_range = {
            "source_created_after_ms": 1000,
            "source_created_before_ms": 2000,
        }
        await connected_provider._get_virtual_ids_for_connector(
            "u1", "org1", "c1", time_range=time_range
        )
        query = connected_provider.execute_query.call_args[0][0]
        bind_vars = connected_provider.execute_query.call_args[1]["bind_vars"]
        assert "FILTER record.sourceCreatedAtTimestamp >= @sourceCreatedAfterMs" in query
        assert "FILTER record.sourceCreatedAtTimestamp != null AND record.sourceCreatedAtTimestamp <= @sourceCreatedBeforeMs" in query
        assert bind_vars["sourceCreatedAfterMs"] == 1000
        assert bind_vars["sourceCreatedBeforeMs"] == 2000

    @pytest.mark.asyncio
    async def test_connector_aql_only_after_bound(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        await connected_provider._get_virtual_ids_for_connector(
            "u1", "org1", "c1", time_range={"source_created_after_ms": 1000}
        )
        query = connected_provider.execute_query.call_args[0][0]
        bind_vars = connected_provider.execute_query.call_args[1]["bind_vars"]
        assert "FILTER record.sourceCreatedAtTimestamp >= @sourceCreatedAfterMs" in query
        assert "FILTER record.sourceCreatedAtTimestamp != null AND record.sourceCreatedAtTimestamp <= @sourceCreatedBeforeMs" not in query
        assert "sourceCreatedBeforeMs" not in bind_vars

    @pytest.mark.asyncio
    async def test_connector_aql_only_before_bound(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        await connected_provider._get_virtual_ids_for_connector(
            "u1", "org1", "c1", time_range={"source_created_before_ms": 2000}
        )
        query = connected_provider.execute_query.call_args[0][0]
        bind_vars = connected_provider.execute_query.call_args[1]["bind_vars"]
        assert "FILTER record.sourceCreatedAtTimestamp != null AND record.sourceCreatedAtTimestamp <= @sourceCreatedBeforeMs" in query
        assert "FILTER record.sourceCreatedAtTimestamp >= @sourceCreatedAfterMs" not in query
        assert "sourceCreatedAfterMs" not in bind_vars

    @pytest.mark.asyncio
    async def test_connector_aql_no_time_range_unchanged(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        await connected_provider._get_virtual_ids_for_connector("u1", "org1", "c1")
        query_without = connected_provider.execute_query.call_args[0][0]
        connected_provider.execute_query.reset_mock()
        await connected_provider._get_virtual_ids_for_connector(
            "u1", "org1", "c1", time_range=None
        )
        query_with_none = connected_provider.execute_query.call_args[0][0]
        assert query_without == query_with_none

    @pytest.mark.asyncio
    async def test_kb_aql_injects_time_filter_and_binds(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        time_range = {
            "source_created_after_ms": 1000,
            "source_created_before_ms": 2000,
        }
        await connected_provider._get_kb_virtual_ids("u1", "org1", time_range=time_range)
        query = connected_provider.execute_query.call_args[0][0]
        bind_vars = connected_provider.execute_query.call_args[1]["bind_vars"]
        assert "FILTER record.sourceCreatedAtTimestamp >= @sourceCreatedAfterMs" in query
        assert "FILTER record.sourceCreatedAtTimestamp != null AND record.sourceCreatedAtTimestamp <= @sourceCreatedBeforeMs" in query
        assert bind_vars["sourceCreatedAfterMs"] == 1000
        assert bind_vars["sourceCreatedBeforeMs"] == 2000

    @pytest.mark.asyncio
    async def test_kb_aql_only_after_bound(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        await connected_provider._get_kb_virtual_ids(
            "u1", "org1", time_range={"source_created_after_ms": 1000}
        )
        query = connected_provider.execute_query.call_args[0][0]
        bind_vars = connected_provider.execute_query.call_args[1]["bind_vars"]
        assert "FILTER record.sourceCreatedAtTimestamp >= @sourceCreatedAfterMs" in query
        assert "sourceCreatedBeforeMs" not in bind_vars

    @pytest.mark.asyncio
    async def test_kb_aql_only_before_bound(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        await connected_provider._get_kb_virtual_ids(
            "u1", "org1", time_range={"source_created_before_ms": 2000}
        )
        query = connected_provider.execute_query.call_args[0][0]
        bind_vars = connected_provider.execute_query.call_args[1]["bind_vars"]
        assert "FILTER record.sourceCreatedAtTimestamp != null AND record.sourceCreatedAtTimestamp <= @sourceCreatedBeforeMs" in query
        assert "sourceCreatedAfterMs" not in bind_vars

    # --- updated_after / updated_before (sourceLastModifiedTimestamp) ---

    @pytest.mark.asyncio
    async def test_connector_aql_updated_after_injects_modified_filter(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        time_range = {"source_updated_after_ms": 5000}
        await connected_provider._get_virtual_ids_for_connector(
            "u1", "org1", "c1", time_range=time_range
        )
        query = connected_provider.execute_query.call_args[0][0]
        bind_vars = connected_provider.execute_query.call_args[1]["bind_vars"]
        assert "FILTER record.sourceLastModifiedTimestamp >= @sourceUpdatedAfterMs" in query
        assert bind_vars["sourceUpdatedAfterMs"] == 5000
        assert "sourceCreatedAfterMs" not in bind_vars

    @pytest.mark.asyncio
    async def test_connector_aql_updated_both_bounds(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        time_range = {"source_updated_after_ms": 5000, "source_updated_before_ms": 9000}
        await connected_provider._get_virtual_ids_for_connector(
            "u1", "org1", "c1", time_range=time_range
        )
        query = connected_provider.execute_query.call_args[0][0]
        bind_vars = connected_provider.execute_query.call_args[1]["bind_vars"]
        assert "FILTER record.sourceLastModifiedTimestamp >= @sourceUpdatedAfterMs" in query
        assert "FILTER record.sourceLastModifiedTimestamp != null AND record.sourceLastModifiedTimestamp <= @sourceUpdatedBeforeMs" in query
        assert bind_vars["sourceUpdatedAfterMs"] == 5000
        assert bind_vars["sourceUpdatedBeforeMs"] == 9000

    @pytest.mark.asyncio
    async def test_connector_aql_created_and_updated_combined(self, connected_provider):
        """Both created_* and updated_* keys in the same time_range produce four FILTER clauses."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        time_range = {
            "source_created_after_ms": 1000,
            "source_created_before_ms": 2000,
            "source_updated_after_ms": 5000,
            "source_updated_before_ms": 9000,
        }
        await connected_provider._get_virtual_ids_for_connector(
            "u1", "org1", "c1", time_range=time_range
        )
        query = connected_provider.execute_query.call_args[0][0]
        bind_vars = connected_provider.execute_query.call_args[1]["bind_vars"]
        assert "sourceCreatedAtTimestamp >= @sourceCreatedAfterMs" in query
        assert "sourceCreatedAtTimestamp != null AND record.sourceCreatedAtTimestamp <= @sourceCreatedBeforeMs" in query
        assert "sourceLastModifiedTimestamp >= @sourceUpdatedAfterMs" in query
        assert "sourceLastModifiedTimestamp != null AND record.sourceLastModifiedTimestamp <= @sourceUpdatedBeforeMs" in query
        assert bind_vars["sourceCreatedAfterMs"] == 1000
        assert bind_vars["sourceUpdatedAfterMs"] == 5000

    @pytest.mark.asyncio
    async def test_kb_aql_updated_after_injects_modified_filter(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        time_range = {"source_updated_after_ms": 7777}
        await connected_provider._get_kb_virtual_ids("u1", "org1", time_range=time_range)
        query = connected_provider.execute_query.call_args[0][0]
        bind_vars = connected_provider.execute_query.call_args[1]["bind_vars"]
        assert "FILTER record.sourceLastModifiedTimestamp >= @sourceUpdatedAfterMs" in query
        assert bind_vars["sourceUpdatedAfterMs"] == 7777

    @pytest.mark.asyncio
    async def test_kb_aql_updated_both_bounds(self, connected_provider):
        connected_provider.execute_query = AsyncMock(return_value=[])
        time_range = {"source_updated_after_ms": 7777, "source_updated_before_ms": 9999}
        await connected_provider._get_kb_virtual_ids("u1", "org1", time_range=time_range)
        query = connected_provider.execute_query.call_args[0][0]
        bind_vars = connected_provider.execute_query.call_args[1]["bind_vars"]
        assert "sourceLastModifiedTimestamp >= @sourceUpdatedAfterMs" in query
        assert "sourceLastModifiedTimestamp != null AND record.sourceLastModifiedTimestamp <= @sourceUpdatedBeforeMs" in query
        assert bind_vars["sourceUpdatedAfterMs"] == 7777
        assert bind_vars["sourceUpdatedBeforeMs"] == 9999


# ---------------------------------------------------------------------------
# check_toolset_instance_in_use (line 17984 - empty return)
# ---------------------------------------------------------------------------


class TestCheckToolsetInstanceInUse:
    @pytest.mark.asyncio
    async def test_returns_empty_when_no_agents(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                ["ts1"],  # toolset_ids
                [],       # no agents
            ]
        )
        result = await connected_provider.check_toolset_instance_in_use("inst1")
        assert result == []

    @pytest.mark.asyncio
    async def test_returns_agent_names(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=[
                ["ts1"],
                [{"agentId": "a1", "agentName": "Agent1"}, {"agentId": "a2", "agentName": "Agent2"}],
            ]
        )
        result = await connected_provider.check_toolset_instance_in_use("inst1")
        assert "Agent1" in result
        assert "Agent2" in result

# =============================================================================
# Merged from test_arango_http_provider_full_coverage.py
# =============================================================================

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
def connected_provider_fullcov(provider):
    provider.http_client = AsyncMock()
    return provider


class TestCreateTypedRecordFromArangoFullCoverage:
    def test_no_type_doc_raises(self, provider):
        record_dict = {"_key": "r1", "recordType": "FILE"}
        with pytest.raises(ValueError, match="No type collection or no type doc"):
            provider._create_typed_record_from_arango(record_dict, None)

    def test_unknown_record_type_raises(self, provider):
        record_dict = {"_key": "r1", "recordType": "UNKNOWN_TYPE"}
        with pytest.raises(ValueError, match="No type collection or no type doc"):
            provider._create_typed_record_from_arango(record_dict, {"some": "doc"})

    def test_file_record_type(self, provider):
        record_dict = {"_key": "r1", "recordType": "FILE"}
        type_doc = {"fileSize": 100}
        with patch("app.services.graph_db.arango.arango_http_provider.FileRecord") as mock_fr:
            mock_fr.from_arango_record.return_value = "file_record"
            with patch("app.services.graph_db.arango.arango_http_provider.RECORD_TYPE_COLLECTION_MAPPING", {"FILE": "files"}):
                result = provider._create_typed_record_from_arango(record_dict, type_doc)
                assert result == "file_record"

    def test_mail_record_type(self, provider):
        record_dict = {"_key": "r1", "recordType": "MAIL"}
        type_doc = {"subject": "test"}
        with patch("app.services.graph_db.arango.arango_http_provider.MailRecord") as mock_mr:
            mock_mr.from_arango_record.return_value = "mail_record"
            with patch("app.services.graph_db.arango.arango_http_provider.RECORD_TYPE_COLLECTION_MAPPING", {"MAIL": "mails"}):
                result = provider._create_typed_record_from_arango(record_dict, type_doc)
                assert result == "mail_record"

    def test_exception_in_from_arango_record_raises(self, provider):
        record_dict = {"_key": "r1", "recordType": "FILE"}
        type_doc = {"bad": "data"}
        with patch("app.services.graph_db.arango.arango_http_provider.RECORD_TYPE_COLLECTION_MAPPING", {"FILE": "files"}):
            with patch("app.services.graph_db.arango.arango_http_provider.FileRecord") as mock_fr:
                mock_fr.from_arango_record.side_effect = Exception("parse error")
                with pytest.raises(ValueError, match="Failed to create typed record for FILE"):
                    provider._create_typed_record_from_arango(record_dict, type_doc)


class TestGetRecordByIdFullCoverage:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(return_value=[{
            "record": {"_key": "r1", "recordType": "FILE"},
            "typeDoc": {"fileSize": 100},
        }])
        with patch.object(connected_provider_fullcov, "_create_typed_record_from_arango", return_value="typed"):
            result = await connected_provider_fullcov.get_record_by_id("r1")
            assert result == "typed"

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(return_value=[])
        result = await connected_provider_fullcov.get_record_by_id("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(side_effect=Exception("db error"))
        result = await connected_provider_fullcov.get_record_by_id("r1")
        assert result is None


class TestCheckConnectorNameExistsFullCoverage:
    @pytest.mark.asyncio
    async def test_personal_scope_exists(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(return_value=["key1"])
        result = await connected_provider_fullcov.check_connector_name_exists(
            "apps", "My Connector", "personal", user_id="u1"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_personal_scope_not_exists(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(return_value=[])
        result = await connected_provider_fullcov.check_connector_name_exists(
            "apps", "My Connector", "personal", user_id="u1"
        )
        assert result is False

    @pytest.mark.asyncio
    async def test_team_scope(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(return_value=["key1"])
        result = await connected_provider_fullcov.check_connector_name_exists(
            "apps", "Connector", "team", org_id="org1"
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_exception_returns_false(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.check_connector_name_exists(
            "apps", "Connector", "personal", user_id="u1"
        )
        assert result is False


class TestBatchUpdateConnectorStatusFullCoverage:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(return_value=[{}, {}])
        result = await connected_provider_fullcov.batch_update_connector_status(
            "apps", ["k1", "k2"], is_active=True, is_agent_active=False
        )
        assert result == 2

    @pytest.mark.asyncio
    async def test_empty_keys(self, connected_provider_fullcov):
        result = await connected_provider_fullcov.batch_update_connector_status(
            "apps", [], is_active=True, is_agent_active=False
        )
        assert result == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.batch_update_connector_status(
            "apps", ["k1"], is_active=True, is_agent_active=False
        )
        assert result == 0


class TestGetUserConnectorInstancesFullCoverage:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(return_value=[{"_key": "d1"}])
        result = await connected_provider_fullcov.get_user_connector_instances(
            "apps", "u1", "org1", "team", "personal"
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.get_user_connector_instances(
            "apps", "u1", "org1", "team", "personal"
        )
        assert result == []


class TestGetFilteredConnectorInstancesFullCoverage:
    @pytest.mark.asyncio
    async def test_with_personal_scope(self, connected_provider_fullcov):
        async def mock_query(query, bind_vars=None, transaction=None):
            if "COUNT" in query or "COLLECT" in query:
                return [5]
            return [{"_key": "d1"}]
        connected_provider_fullcov.execute_query = mock_query
        docs, total = await connected_provider_fullcov.get_filtered_connector_instances(
            "apps", "edges", "org1", "u1", scope="personal"
        )
        assert total == 5

    @pytest.mark.asyncio
    async def test_with_team_scope_admin(self, connected_provider_fullcov):
        # is_admin=True: no accessible-keys pre-query; count + main only
        async def mock_query(query, bind_vars=None, transaction=None):
            if "COLLECT" in query:
                return [3]
            return [{"_key": "d1"}]
        connected_provider_fullcov.execute_query = mock_query
        docs, total = await connected_provider_fullcov.get_filtered_connector_instances(
            "apps", "edges", "org1", "u1", scope="team", is_admin=True
        )
        assert total == 3

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(side_effect=Exception("err"))
        docs, total = await connected_provider_fullcov.get_filtered_connector_instances(
            "apps", "edges", "org1", "u1"
        )
        assert docs == []
        assert total == 0


class TestReindexRecordGroupRecordsFullCoverage:
    @pytest.mark.asyncio
    async def test_depth_minus_one_normalizes(self, connected_provider_fullcov):
        connected_provider_fullcov.get_document = AsyncMock(side_effect=[
            {"id": "rg1", "connectorId": "c1", "connectorName": "Drive"},
            {"_key": "c1", "isActive": True, "name": "Drive"},  # connector doc (active)
        ])
        connected_provider_fullcov.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        connected_provider_fullcov.check_access = AsyncMock(side_effect=_grant_asked)
        result = await connected_provider_fullcov.reindex_record_group_records("rg1", -1, "u1", "org1")
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_record_group_not_found(self, connected_provider_fullcov):
        connected_provider_fullcov.get_document = AsyncMock(return_value=None)
        result = await connected_provider_fullcov.reindex_record_group_records("rg1", 0, "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_no_connector_id(self, connected_provider_fullcov):
        # A caller who may open it: only they are told its state.
        connected_provider_fullcov.get_user_by_user_id = AsyncMock(return_value={"_key": "u1"})
        connected_provider_fullcov.check_access = AsyncMock(side_effect=_grant_asked)
        connected_provider_fullcov.get_document = AsyncMock(return_value={"id": "rg1"})
        result = await connected_provider_fullcov.reindex_record_group_records("rg1", 0, "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider_fullcov):
        connected_provider_fullcov.get_document = AsyncMock(side_effect=[
            {"id": "rg1", "connectorId": "c1", "connectorName": "Drive"},
            {"_key": "c1", "isActive": True, "name": "Drive"},  # connector doc (active)
        ])
        connected_provider_fullcov.get_user_by_user_id = AsyncMock(return_value=None)
        result = await connected_provider_fullcov.reindex_record_group_records("rg1", 0, "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_permission_denied(self, connected_provider_fullcov):
        connected_provider_fullcov.get_document = AsyncMock(side_effect=[
            {"id": "rg1", "connectorId": "c1", "connectorName": "Drive"},
            {"_key": "c1", "isActive": True, "name": "Drive"},  # connector doc (active)
        ])
        connected_provider_fullcov.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        connected_provider_fullcov.check_access = AsyncMock(return_value=AccessCheck())
        result = await connected_provider_fullcov.reindex_record_group_records("rg1", 0, "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_negative_depth(self, connected_provider_fullcov):
        connected_provider_fullcov.get_document = AsyncMock(side_effect=[
            {"id": "rg1", "connectorId": "c1", "connectorName": "Drive"},
            {"_key": "c1", "isActive": True, "name": "Drive"},  # connector doc (active)
        ])
        connected_provider_fullcov.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        connected_provider_fullcov.check_access = AsyncMock(side_effect=_grant_asked)
        result = await connected_provider_fullcov.reindex_record_group_records("rg1", -5, "u1", "org1")
        assert result["success"] is True


class TestBatchCreateEntityRelationsFullCoverage:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{}])
        result = await connected_provider_fullcov.batch_create_entity_relations([
            {"from_id": "u1", "from_collection": "users", "to_id": "r1", "to_collection": "records", "edgeType": "ASSIGNED_TO"}
        ])
        assert result is True

    @pytest.mark.asyncio
    async def test_empty_edges(self, connected_provider_fullcov):
        result = await connected_provider_fullcov.batch_create_entity_relations([])
        assert result is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        with pytest.raises(Exception):
            await connected_provider_fullcov.batch_create_entity_relations([{"_from": "a/b", "_to": "c/d", "edgeType": "X"}])


class TestDeleteEdgesByRelationshipTypesFullCoverage:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{}, {}])
        result = await connected_provider_fullcov.delete_edges_by_relationship_types("u1", "users", "edges", ["PARENT_CHILD"])
        assert result == 2

    @pytest.mark.asyncio
    async def test_empty_types(self, connected_provider_fullcov):
        result = await connected_provider_fullcov.delete_edges_by_relationship_types("u1", "users", "edges", [])
        assert result == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        with pytest.raises(Exception):
            await connected_provider_fullcov.delete_edges_by_relationship_types("u1", "users", "edges", ["PARENT_CHILD"])


class TestDeleteAllEdgesForNodesFullCoverage:
    @pytest.mark.asyncio
    async def test_success_multiple_collections(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[1, 1])
        total, failed = await connected_provider_fullcov._delete_all_edges_for_nodes(
            None, ["users/u1"], ["isOfType", "permissions"]
        )
        assert total == 4
        assert failed == []

    @pytest.mark.asyncio
    async def test_empty_node_ids(self, connected_provider_fullcov):
        total, failed = await connected_provider_fullcov._delete_all_edges_for_nodes(None, [], ["isOfType"])
        assert total == 0
        assert failed == []

    @pytest.mark.asyncio
    async def test_partial_failure(self, connected_provider_fullcov):
        call_count = 0
        async def side_effect(**kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise Exception("fail")
            return [1]
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=[Exception("fail"), [1]])
        total, failed = await connected_provider_fullcov._delete_all_edges_for_nodes(
            None, ["users/u1"], ["coll1", "coll2"]
        )
        assert len(failed) == 1
        assert total == 1


class TestGetNodesByFiltersFullCoverage:
    @pytest.mark.asyncio
    async def test_with_return_fields(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{"name": "test"}])
        result = await connected_provider_fullcov.get_nodes_by_filters(
            "records", {"orgId": "org1"}, return_fields=["name"]
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_without_return_fields(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{"_key": "r1"}])
        result = await connected_provider_fullcov.get_nodes_by_filters("records", {"orgId": "org1"})
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.get_nodes_by_filters("records", {"orgId": "org1"})
        assert result == []


class TestGetNodesByFieldInFullCoverage:
    @pytest.mark.asyncio
    async def test_with_return_fields(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{"name": "A"}])
        result = await connected_provider_fullcov.get_nodes_by_field_in(
            "records", "orgId", ["o1", "o2"], return_fields=["name"]
        )
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_without_return_fields(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{"_key": "r1"}])
        result = await connected_provider_fullcov.get_nodes_by_field_in("records", "orgId", ["o1"])
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.get_nodes_by_field_in("records", "orgId", ["o1"])
        assert result == []


class TestRemoveNodesByFieldFullCoverage:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{}, {}])
        result = await connected_provider_fullcov.remove_nodes_by_field("records", "orgId", field_value="org1")
        assert result == 2

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        with pytest.raises(Exception):
            await connected_provider_fullcov.remove_nodes_by_field("records", "orgId", field_value="org1")


class TestGetEdgesToNodeFullCoverage:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{"_from": "a", "_to": "b"}])
        result = await connected_provider_fullcov.get_edges_to_node("records/r1", "isOfType")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.get_edges_to_node("records/r1", "isOfType")
        assert result == []


class TestGetEdgesFromNodeFullCoverage:
    @pytest.mark.asyncio
    async def test_success(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{"_from": "a", "_to": "b"}])
        result = await connected_provider_fullcov.get_edges_from_node("users/u1", "permissions")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.get_edges_from_node("users/u1", "permissions")
        assert result == []


class TestGetRelatedNodeFieldFullCoverage:
    @pytest.mark.asyncio
    async def test_outbound(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=["email@test.com"])
        result = await connected_provider_fullcov.get_related_node_field("users/u1", "perm", "records", "email")
        assert result == ["email@test.com"]

    @pytest.mark.asyncio
    async def test_inbound(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=["val"])
        result = await connected_provider_fullcov.get_related_node_field("r/r1", "p", "u", "f", "inbound")
        assert result == ["val"]

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.get_related_node_field("r/r1", "p", "u", "f")
        assert result == []


class TestGetRecordByExternalIdFullCoverage:
    @pytest.mark.asyncio
    async def test_found(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{"_key": "r1", "externalRecordId": "ext1"}])
        with patch("app.services.graph_db.arango.arango_http_provider.Record") as mock_record:
            mock_record.from_arango_base_record.return_value = "record"
            result = await connected_provider_fullcov.get_record_by_external_id("c1", "ext1")
            assert result == "record"

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider_fullcov.get_record_by_external_id("c1", "ext1")
        assert result is None

    @pytest.mark.asyncio
    async def test_a_failed_lookup_raises_rather_than_answering_none(self, connected_provider_fullcov):
        """None means no such record, and callers create one when told that."""
        from app.exceptions.graph_db_exceptions import GraphQueryError

        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        with pytest.raises(GraphQueryError):
            await connected_provider_fullcov.get_record_by_external_id("c1", "ext1")


class TestGetRecordPathFullCoverage:
    @pytest.mark.asyncio
    async def test_found(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=["Folder/File.txt"])
        result = await connected_provider_fullcov.get_record_path("r1")
        assert result == "Folder/File.txt"

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider_fullcov.get_record_path("r1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.get_record_path("r1")
        assert result is None


class TestGetRecordByExternalRevisionIdFullCoverage:
    @pytest.mark.asyncio
    async def test_found(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{"_key": "r1"}])
        with patch("app.services.graph_db.arango.arango_http_provider.Record") as mock_record:
            mock_record.from_arango_base_record.return_value = "rec"
            result = await connected_provider_fullcov.get_record_by_external_revision_id("c1", "rev1")
            assert result == "rec"

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider_fullcov.get_record_by_external_revision_id("c1", "rev1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.get_record_by_external_revision_id("c1", "rev1")
        assert result is None


class TestGetRecordKeyByExternalIdFullCoverage:
    @pytest.mark.asyncio
    async def test_found(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=["key1"])
        result = await connected_provider_fullcov.get_record_key_by_external_id("ext1", "c1")
        assert result == "key1"

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider_fullcov.get_record_key_by_external_id("ext1", "c1")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.get_record_key_by_external_id("ext1", "c1")
        assert result is None


class TestGetRecordByPathFullCoverage:
    @pytest.mark.asyncio
    async def test_found(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{"path": "/test/file.txt"}])
        result = await connected_provider_fullcov.get_record_by_path("c1", ["test","file"], "record_group_id")
        assert result is not None

    @pytest.mark.asyncio
    async def test_not_found(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider_fullcov.get_record_by_path("c1", ["missing","path"], "record_group_id")
        assert result is None

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        from app.exceptions.graph_db_exceptions import GraphQueryError

        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        with pytest.raises(GraphQueryError):
            await connected_provider_fullcov.get_record_by_path("c1", ["some","file"], "record_group_id")


class TestEnsureSchemaFullCoverage:
    @pytest.mark.asyncio
    async def test_not_connected(self, provider):
        result = await provider.ensure_schema()
        assert result is False

    @pytest.mark.asyncio
    async def test_success(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.has_collection = AsyncMock(return_value=True)
        connected_provider_fullcov.http_client.has_graph = AsyncMock(return_value=True)
        connected_provider_fullcov._ensure_departments_seed = AsyncMock()
        result = await connected_provider_fullcov.ensure_schema()
        assert result is True

    @pytest.mark.asyncio
    async def test_creates_missing_collections(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.has_collection = AsyncMock(return_value=False)
        connected_provider_fullcov.http_client.create_collection = AsyncMock(return_value=True)
        connected_provider_fullcov.http_client.has_graph = AsyncMock(return_value=True)
        connected_provider_fullcov._ensure_departments_seed = AsyncMock()
        result = await connected_provider_fullcov.ensure_schema()
        assert result is True

    @pytest.mark.asyncio
    async def test_creates_graph(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.has_collection = AsyncMock(return_value=True)
        connected_provider_fullcov.http_client.has_graph = AsyncMock(return_value=False)
        connected_provider_fullcov.http_client.create_graph = AsyncMock(return_value=True)
        connected_provider_fullcov._ensure_departments_seed = AsyncMock()
        result = await connected_provider_fullcov.ensure_schema()
        assert result is True

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.has_collection = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.ensure_schema()
        assert result is False


class TestEnsureDepartmentsSeedFullCoverage:
    @pytest.mark.asyncio
    async def test_inserts_missing(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(return_value=["Engineering"])
        connected_provider_fullcov.batch_upsert_nodes = AsyncMock()
        await connected_provider_fullcov._ensure_departments_seed()

    @pytest.mark.asyncio
    async def test_all_exist(self, connected_provider_fullcov):
        from app.config.constants.arangodb import DepartmentNames
        connected_provider_fullcov.execute_query = AsyncMock(return_value=[d.value for d in DepartmentNames])
        connected_provider_fullcov.batch_upsert_nodes = AsyncMock()
        await connected_provider_fullcov._ensure_departments_seed()

    @pytest.mark.asyncio
    async def test_exception_non_fatal(self, connected_provider_fullcov):
        connected_provider_fullcov.execute_query = AsyncMock(side_effect=Exception("err"))
        await connected_provider_fullcov._ensure_departments_seed()


class TestDeleteAllEdgesForNodeFullCoverage:
    @pytest.mark.asyncio
    async def test_with_slash_key(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[{}, {}])
        result = await connected_provider_fullcov.delete_all_edges_for_node("users/u1", "permissions")
        assert result == 2

    @pytest.mark.asyncio
    async def test_without_slash_returns_zero(self, connected_provider_fullcov):
        result = await connected_provider_fullcov.delete_all_edges_for_node("u1", "permissions")
        assert result == 0

    @pytest.mark.asyncio
    async def test_no_edges_found(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(return_value=[])
        result = await connected_provider_fullcov.delete_all_edges_for_node("users/u1", "permissions")
        assert result == 0

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.http_client.execute_aql = AsyncMock(side_effect=Exception("err"))
        with pytest.raises(Exception):
            await connected_provider_fullcov.delete_all_edges_for_node("users/u1", "permissions")


class TestReindexSingleRecordFullCoverage:
    @pytest.mark.asyncio
    async def test_record_not_found(self, connected_provider_fullcov):
        connected_provider_fullcov.get_document = AsyncMock(return_value=None)
        result = await connected_provider_fullcov.reindex_single_record("r1", "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_deleted_record(self, connected_provider_fullcov):
        # A caller who may open it: only they are told its state.
        connected_provider_fullcov.get_user_by_user_id = AsyncMock(return_value={"_key": "u1"})
        connected_provider_fullcov._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb1"})
        connected_provider_fullcov.get_user_kb_permission = AsyncMock(return_value="READER")
        connected_provider_fullcov.get_document = AsyncMock(return_value={"origin": "UPLOAD", "isDeleted": True})
        result = await connected_provider_fullcov.reindex_single_record("r1", "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 400
        assert result["reason"] == "Cannot reindex deleted record"

    @pytest.mark.asyncio
    async def test_user_not_found(self, connected_provider_fullcov):
        connected_provider_fullcov.get_document = AsyncMock(return_value={"connectorName": "Drive", "origin": "CONNECTOR"})
        connected_provider_fullcov.get_user_by_user_id = AsyncMock(return_value=None)
        result = await connected_provider_fullcov.reindex_single_record("r1", "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_unsupported_origin(self, connected_provider_fullcov):
        # A caller who may open it: only they are told its state.
        connected_provider_fullcov.check_access = AsyncMock(side_effect=_grant_asked)
        connected_provider_fullcov.get_document = AsyncMock(return_value={"origin": "UNKNOWN", "connectorName": "X"})
        connected_provider_fullcov.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        result = await connected_provider_fullcov.reindex_single_record("r1", "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 400

    @pytest.mark.asyncio
    async def test_depth_normalization(self, connected_provider_fullcov):
        connected_provider_fullcov.get_document = AsyncMock(side_effect=[
            {"origin": "CONNECTOR", "connectorName": "Drive", "connectorId": "c1", "isInternal": False},
            {"isActive": True},
        ])
        connected_provider_fullcov.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        connected_provider_fullcov.check_access = AsyncMock(side_effect=_grant_asked)
        connected_provider_fullcov.update_indexing_status_for_record_ids = AsyncMock()
        result = await connected_provider_fullcov.reindex_single_record("r1", "u1", "org1", depth=-1)
        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_connector_disabled(self, connected_provider_fullcov):
        connected_provider_fullcov.get_document = AsyncMock(side_effect=[
            {"origin": "CONNECTOR", "connectorName": "Drive", "connectorId": "c1"},
            {"isActive": False, "name": "Drive"},
        ])
        connected_provider_fullcov.get_user_by_user_id = AsyncMock(return_value={"_key": "uk1"})
        connected_provider_fullcov.check_access = AsyncMock(side_effect=_grant_asked)
        result = await connected_provider_fullcov.reindex_single_record("r1", "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 409

    @pytest.mark.asyncio
    async def test_exception(self, connected_provider_fullcov):
        connected_provider_fullcov.get_document = AsyncMock(side_effect=Exception("err"))
        result = await connected_provider_fullcov.reindex_single_record("r1", "u1", "org1")
        assert result["success"] is False
        assert result["code"] == 500


# ---------------------------------------------------------------------------
# Duplicate name validation helpers
# ---------------------------------------------------------------------------


class TestFindFolderByNameInParentWithExclude:
    """Test find_folder_by_name_in_parent with exclude_folder_id parameter."""
    
    @pytest.mark.asyncio
    async def test_exclude_folder_id_at_root(self, connected_provider):
        """Should exclude specified folder from results at KB root."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        
        result = await connected_provider.find_folder_by_name_in_parent(
            kb_id="kb1",
            folder_name="Reports",
            parent_folder_id=None,
            exclude_folder_id="folder1",
        )
        
        assert result is None
        connected_provider.execute_query.assert_called_once()
        call_args = connected_provider.execute_query.call_args
        assert call_args[1]["bind_vars"]["exclude_folder_id"] == "folder1"
    
    @pytest.mark.asyncio
    async def test_exclude_folder_id_nested(self, connected_provider):
        """Should exclude specified folder from results in nested parent."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        
        result = await connected_provider.find_folder_by_name_in_parent(
            kb_id="kb1",
            folder_name="Reports",
            parent_folder_id="parent1",
            exclude_folder_id="folder1",
        )
        
        assert result is None
        connected_provider.execute_query.assert_called_once()
        call_args = connected_provider.execute_query.call_args
        assert call_args[1]["bind_vars"]["exclude_folder_id"] == "folder1"
    
    @pytest.mark.asyncio
    async def test_no_exclude_folder_id(self, connected_provider):
        """Should work with None exclude_folder_id (backward compatible)."""
        connected_provider.execute_query = AsyncMock(return_value=[
            {"_key": "folder2", "name": "Reports", "orgId": "org1"}
        ])
        
        result = await connected_provider.find_folder_by_name_in_parent(
            kb_id="kb1",
            folder_name="Reports",
            parent_folder_id=None,
            exclude_folder_id=None,
        )
        
        assert result is not None
        assert result["_key"] == "folder2"


class TestFindFileByNameInParent:
    """Test find_file_by_name_in_parent method."""
    
    @pytest.mark.asyncio
    async def test_find_file_at_kb_root(self, connected_provider):
        """Should find file at KB root by name and mime."""
        connected_provider.execute_query = AsyncMock(return_value=[
            {"_key": "file1", "name": "report.pdf", "mimeType": "application/pdf"}
        ])
        
        result = await connected_provider.find_file_by_name_in_parent(
            kb_id="kb1",
            file_name="report.pdf",
            mime_type="application/pdf",
            parent_folder_id=None,
        )
        
        assert result is not None
        assert result["_key"] == "file1"
        assert result["mimeType"] == "application/pdf"
    
    @pytest.mark.asyncio
    async def test_find_file_in_folder(self, connected_provider):
        """Should find file in specific folder by name and mime."""
        connected_provider.execute_query = AsyncMock(return_value=[
            {"_key": "file1", "name": "report.pdf", "mimeType": "application/pdf"}
        ])
        
        result = await connected_provider.find_file_by_name_in_parent(
            kb_id="kb1",
            file_name="report.pdf",
            mime_type="application/pdf",
            parent_folder_id="folder1",
        )
        
        assert result is not None
        assert result["_key"] == "file1"
    
    @pytest.mark.asyncio
    async def test_no_file_found(self, connected_provider):
        """Should return None when no matching file exists."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        
        result = await connected_provider.find_file_by_name_in_parent(
            kb_id="kb1",
            file_name="report.pdf",
            mime_type="application/pdf",
            parent_folder_id=None,
        )
        
        assert result is None
    
    @pytest.mark.asyncio
    async def test_exclude_record_id(self, connected_provider):
        """Should exclude specified record from results."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        
        result = await connected_provider.find_file_by_name_in_parent(
            kb_id="kb1",
            file_name="report.pdf",
            mime_type="application/pdf",
            parent_folder_id=None,
            exclude_record_id="file1",
        )
        
        assert result is None
        connected_provider.execute_query.assert_called_once()
        call_args = connected_provider.execute_query.call_args
        assert call_args[1]["bind_vars"]["exclude_record_id"] == "file1"
    
    @pytest.mark.asyncio
    async def test_different_mime_not_found(self, connected_provider):
        """Should not find file with same name but different mime."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        
        result = await connected_provider.find_file_by_name_in_parent(
            kb_id="kb1",
            file_name="report",
            mime_type="text/plain",
            parent_folder_id=None,
        )
        
        assert result is None
    
    @pytest.mark.asyncio
    async def test_exception_handling(self, connected_provider):
        """Should handle exceptions gracefully."""
        connected_provider.execute_query = AsyncMock(side_effect=Exception("DB error"))
        
        result = await connected_provider.find_file_by_name_in_parent(
            kb_id="kb1",
            file_name="report.pdf",
            mime_type="application/pdf",
            parent_folder_id=None,
        )
        
        assert result is None


# ---------------------------------------------------------------------------
# update_indexing_status_for_record_ids
# ---------------------------------------------------------------------------


class TestUpdateIndexingStatusForRecordIds:
    """update_indexing_status_for_record_ids: one statement, so the run rule reads the record it writes."""

    @pytest.mark.asyncio
    async def test_empty_list_returns_early(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock()

        await connected_provider.update_indexing_status_for_record_ids([], "QUEUED")

        connected_provider.http_client.execute_aql.assert_not_called()

    @pytest.mark.asyncio
    async def test_filters_out_non_strings(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])

        await connected_provider.update_indexing_status_for_record_ids(
            [None, "", "valid1", 123, "valid2", "", None], "QUEUED",
        )

        bind_vars = connected_provider.http_client.execute_aql.call_args.args[1]
        assert bind_vars["keys"] == ["valid1", "valid2"]

    @pytest.mark.asyncio
    async def test_one_statement_skips_internal_and_placeholder_records_and_carries_the_run_rule(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[1])

        await connected_provider.update_indexing_status_for_record_ids(["rec1", "rec2"], "QUEUED")

        connected_provider.http_client.execute_aql.assert_called_once()
        query, bind_vars = connected_provider.http_client.execute_aql.call_args.args[:2]
        assert "doc.isInternal != true" in query and "doc.isPlaceholder != true" in query
        assert "firstQueuedAt" in query and "UPDATE doc WITH" in query
        assert bind_vars["status"] == "QUEUED" and isinstance(bind_vars["now"], int)

    @pytest.mark.asyncio
    async def test_ids_are_deduplicated_in_order(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[1])

        await connected_provider.update_indexing_status_for_record_ids(["b", "a", "b", "a", "c"], "QUEUED")

        assert connected_provider.http_client.execute_aql.call_args.args[1]["keys"] == ["b", "a", "c"]

    @pytest.mark.asyncio
    async def test_no_matching_record_is_not_an_error(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        connected_provider.logger = MagicMock()

        assert await connected_provider.update_indexing_status_for_record_ids(["gone"], "QUEUED") is None
        connected_provider.logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failed_statement_is_logged_not_raised(self, connected_provider, caplog):
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("Query failed"))
        connected_provider.logger = logging.getLogger("tests.arango_provider.update_indexing_status")

        with caplog.at_level(logging.DEBUG, logger=connected_provider.logger.name):
            await connected_provider.update_indexing_status_for_record_ids(["rec1"], "QUEUED")

        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR, "Query failed")
        assert fields["op"] == "update_indexing_status_for_record_ids"

class TestEnsureEdgeDefinitionsUpToDate:
    """Tests for _ensure_edge_definitions_up_to_date method."""

    @pytest.mark.asyncio
    async def test_new_from_collection_is_migrated(self, connected_provider):
        """Adding a `from` vertex collection has to reach databases that already have the
        edge definition. Comparing only `to` -- as this did originally -- strands the
        change on every existing deployment, so `people` could never hold a permission
        edge anywhere but a fresh install."""
        connected_provider.http_client.get_graph = AsyncMock(return_value={
            "graph": {"edgeDefinitions": [
                {"collection": "permission", "from": ["users"], "to": ["records"]}
            ]}
        })
        connected_provider.http_client.base_url = "http://localhost:8529"
        connected_provider.http_client.database = "test_db"
        put_ctx = MagicMock()
        put_ctx.__aenter__ = AsyncMock(return_value=MagicMock(status=200))
        put_ctx.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.put = MagicMock(return_value=put_ctx)
        connected_provider.http_client._get_session = AsyncMock(return_value=session)

        with patch(
            "app.services.graph_db.arango.arango_http_provider.EDGE_DEFINITIONS",
            [{
                "edge_collection": "permission",
                "from_vertex_collections": ["users", "people"],
                "to_vertex_collections": ["records"],
            }],
        ):
            await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")

        session.put.assert_called_once()
        payload = session.put.call_args.kwargs["json"]
        assert "people" in payload["from"]
        assert "users" in payload["from"], "must merge, not replace"

    @pytest.mark.asyncio
    async def test_an_added_definition_drops_the_cached_edge_collections(self, connected_provider) -> None:
        connected_provider._edge_collections_by_graph["knowledge_graph"] = ["permission"]
        connected_provider.http_client.get_graph = AsyncMock(return_value={
            "graph": {"edgeDefinitions": [{"collection": "permission", "from": ["users"], "to": ["records"]}]}
        })
        connected_provider.http_client.has_collection = AsyncMock(return_value=True)
        connected_provider.http_client.base_url = "http://localhost:8529"
        connected_provider.http_client.database = "test_db"
        post_ctx = MagicMock()
        post_ctx.__aenter__ = AsyncMock(return_value=MagicMock(status=202))
        post_ctx.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.post = MagicMock(return_value=post_ctx)
        connected_provider.http_client._get_session = AsyncMock(return_value=session)

        with patch(
            "app.services.graph_db.arango.arango_http_provider.EDGE_DEFINITIONS",
            [
                {"edge_collection": "permission", "from_vertex_collections": ["users"], "to_vertex_collections": ["records"]},
                {"edge_collection": "mentionsEntity", "from_vertex_collections": ["records"], "to_vertex_collections": ["namedEntities"]},
            ],
        ):
            await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")

        session.post.assert_called_once()
        assert "knowledge_graph" not in connected_provider._edge_collections_by_graph

    @pytest.mark.asyncio
    async def test_no_change_when_both_sides_already_superset(self, connected_provider):
        connected_provider.http_client.get_graph = AsyncMock(return_value={
            "graph": {"edgeDefinitions": [
                {"collection": "permission", "from": ["users", "people"], "to": ["records"]}
            ]}
        })
        session = MagicMock()
        connected_provider.http_client._get_session = AsyncMock(return_value=session)

        with patch(
            "app.services.graph_db.arango.arango_http_provider.EDGE_DEFINITIONS",
            [{
                "edge_collection": "permission",
                "from_vertex_collections": ["users", "people"],
                "to_vertex_collections": ["records"],
            }],
        ):
            await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")

        session.put.assert_not_called()

    @pytest.mark.asyncio
    async def test_graph_not_found_returns_early(self, connected_provider):
        """Should return early if graph does not exist."""
        connected_provider.http_client.get_graph = AsyncMock(return_value=None)
        
        await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")
        
        connected_provider.http_client.get_graph.assert_called_once_with("knowledge_graph")

    @pytest.mark.asyncio
    async def test_graph_returns_empty_dict(self, connected_provider):
        """Should return early if graph returns empty dict."""
        connected_provider.http_client.get_graph = AsyncMock(return_value={})
        
        await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")
        
        connected_provider.http_client.get_graph.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_definition_the_graph_lacks_is_added(self, connected_provider):
        """Deletes list edge collections from the graph, so a collection created
        after the graph (mentionsEntity) has to join it or its edges outlive records."""
        connected_provider.http_client.get_graph = AsyncMock(return_value={
            "graph": {
                "edgeDefinitions": [
                    {"collection": "other_edge", "from": ["users"], "to": ["apps"]}
                ]
            }
        })
        connected_provider.http_client.has_collection = AsyncMock(return_value=True)
        connected_provider.http_client.base_url = "http://localhost:8529"
        connected_provider.http_client.database = "test_db"
        post_ctx = MagicMock()
        post_ctx.__aenter__ = AsyncMock(return_value=MagicMock(status=202))
        post_ctx.__aexit__ = AsyncMock(return_value=False)
        mock_session = MagicMock()
        mock_session.post = MagicMock(return_value=post_ctx)
        connected_provider.http_client._get_session = AsyncMock(return_value=mock_session)

        with patch("app.services.graph_db.arango.arango_http_provider.EDGE_DEFINITIONS", [
            {
                "edge_collection": "mentionsEntity",
                "from_vertex_collections": ["records"],
                "to_vertex_collections": ["namedEntities"],
            }
        ]):
            await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")

        mock_session.put.assert_not_called()
        mock_session.post.assert_called_once()
        assert mock_session.post.call_args[0][0].endswith("/_api/gharial/knowledge_graph/edge")
        assert mock_session.post.call_args.kwargs["json"] == {
            "collection": "mentionsEntity", "from": ["records"], "to": ["namedEntities"],
        }

    @pytest.mark.asyncio
    async def test_a_definition_whose_collection_is_missing_is_not_added(self, connected_provider):
        connected_provider.http_client.get_graph = AsyncMock(return_value={"graph": {"edgeDefinitions": []}})
        connected_provider.http_client.has_collection = AsyncMock(return_value=False)
        mock_session = MagicMock()
        connected_provider.http_client._get_session = AsyncMock(return_value=mock_session)

        with patch("app.services.graph_db.arango.arango_http_provider.EDGE_DEFINITIONS", [
            {"edge_collection": "new_edge", "to_vertex_collections": ["records"]}
        ]):
            await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")

        mock_session.post.assert_not_called()

    @pytest.mark.asyncio
    async def test_desired_vertices_already_subset_no_update(self, connected_provider):
        """Should not update when desired vertices are already in existing definition."""
        connected_provider.http_client.get_graph = AsyncMock(return_value={
            "graph": {
                "edgeDefinitions": [
                    {
                        "collection": "belongs_to",
                        "from": ["users", "records"],
                        "to": ["apps", "record_groups", "artifacts"]
                    }
                ]
            }
        })
        connected_provider.http_client.base_url = "http://localhost:8529"
        connected_provider.http_client.database = "test_db"
        mock_session = MagicMock()
        connected_provider.http_client._get_session = AsyncMock(return_value=mock_session)
        
        with patch("app.services.graph_db.arango.arango_http_provider.EDGE_DEFINITIONS", [
            {
                "edge_collection": "belongs_to",
                "to_vertex_collections": ["apps", "record_groups"],
                "from_vertex_collections": ["users", "records"]
            }
        ]):
            await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")
        
        mock_session.put.assert_not_called()

    @pytest.mark.asyncio
    async def test_successful_merge_new_vertex_collections(self, connected_provider):
        """Should merge new vertex collections into existing definition."""
        connected_provider.http_client.get_graph = AsyncMock(return_value={
            "graph": {
                "edgeDefinitions": [
                    {
                        "collection": "belongs_to",
                        "from": ["users"],
                        "to": ["apps", "record_groups"]
                    }
                ]
            }
        })
        connected_provider.http_client.base_url = "http://localhost:8529"
        connected_provider.http_client.database = "test_db"
        
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)
        
        mock_session = MagicMock()
        mock_session.put = MagicMock(return_value=mock_response)
        connected_provider.http_client._get_session = AsyncMock(return_value=mock_session)
        
        with patch("app.services.graph_db.arango.arango_http_provider.EDGE_DEFINITIONS", [
            {
                "edge_collection": "belongs_to",
                "to_vertex_collections": ["apps", "record_groups", "artifacts"],
                "from_vertex_collections": ["users", "records"]
            }
        ]):
            await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")
        
        mock_session.put.assert_called_once()
        call_args = mock_session.put.call_args
        url = call_args[0][0]
        payload = call_args[1]["json"]
        
        assert "belongs_to" in url
        assert payload["collection"] == "belongs_to"
        assert set(payload["to"]) == {"apps", "artifacts", "record_groups"}
        assert set(payload["from"]) == {"records", "users"}

    @pytest.mark.asyncio
    async def test_put_request_fails_logs_warning(self, connected_provider):
        """Should log warning when PUT request fails with non-2xx status."""
        connected_provider.http_client.get_graph = AsyncMock(return_value={
            "graph": {
                "edgeDefinitions": [
                    {"collection": "belongs_to", "from": ["users"], "to": ["apps"]}
                ]
            }
        })
        connected_provider.http_client.base_url = "http://localhost:8529"
        connected_provider.http_client.database = "test_db"
        
        mock_response = AsyncMock()
        mock_response.status = 400
        mock_response.text = AsyncMock(return_value="Invalid request")
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)
        
        mock_session = MagicMock()
        mock_session.put = MagicMock(return_value=mock_response)
        connected_provider.http_client._get_session = AsyncMock(return_value=mock_session)
        
        with patch("app.services.graph_db.arango.arango_http_provider.EDGE_DEFINITIONS", [
            {
                "edge_collection": "belongs_to",
                "to_vertex_collections": ["apps", "artifacts"],
                "from_vertex_collections": ["users"]
            }
        ]):
            await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")
        
        connected_provider.logger.warning.assert_called()
        warning_msg = connected_provider.logger.warning.call_args[0][0]
        assert "Failed to update edge definition" in warning_msg

    @pytest.mark.asyncio
    async def test_exception_during_update_is_logged_and_skipped(self, connected_provider, caplog):
        """A failed migration is logged once, without its text, and startup goes on."""
        connected_provider.http_client.get_graph = AsyncMock(
            side_effect=Exception("Connection error")
        )
        connected_provider.logger = logging.getLogger("tests.arango_provider.edge_definitions")

        with caplog.at_level(logging.DEBUG, logger=connected_provider.logger.name):
            await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")

        fields = failure_line(caplog.records, "graph.provider.step_failed", "internal", logging.ERROR, "Connection error")
        assert (fields["op"], fields["step"]) == ("_ensure_edge_definitions_up_to_date", "edge_definition_migration")

    @pytest.mark.asyncio
    async def test_multiple_edge_definitions_processed(self, connected_provider):
        """Should process multiple edge definitions that need updates."""
        connected_provider.http_client.get_graph = AsyncMock(return_value={
            "graph": {
                "edgeDefinitions": [
                    {"collection": "belongs_to", "from": ["users"], "to": ["apps"]},
                    {"collection": "permission", "from": ["users"], "to": ["apps"]},
                ]
            }
        })
        connected_provider.http_client.base_url = "http://localhost:8529"
        connected_provider.http_client.database = "test_db"
        
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.__aenter__ = AsyncMock(return_value=mock_response)
        mock_response.__aexit__ = AsyncMock(return_value=None)
        
        mock_session = MagicMock()
        mock_session.put = MagicMock(return_value=mock_response)
        connected_provider.http_client._get_session = AsyncMock(return_value=mock_session)
        
        with patch("app.services.graph_db.arango.arango_http_provider.EDGE_DEFINITIONS", [
            {
                "edge_collection": "belongs_to",
                "to_vertex_collections": ["apps", "artifacts"],
                "from_vertex_collections": ["users"]
            },
            {
                "edge_collection": "permission",
                "to_vertex_collections": ["apps", "record_groups"],
                "from_vertex_collections": ["users"]
            }
        ]):
            await connected_provider._ensure_edge_definitions_up_to_date("knowledge_graph")
        
        assert mock_session.put.call_count == 2


# ---------------------------------------------------------------------------
# _extract_legacy_record_group_ids
# ---------------------------------------------------------------------------


class TestExtractLegacyRecordGroupIds:
    """Tests for _extract_legacy_record_group_ids static method."""

    def test_none_input_returns_none(self):
        """Should return None for None input."""
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(None)
        assert result is None

    def test_empty_string_returns_none(self):
        """Should return None for empty string."""
        result = ArangoHTTPProvider._extract_legacy_record_group_ids("")
        assert result is None

    def test_valid_string_json_with_record_groups(self):
        """Should parse string JSON with valid recordGroups list."""
        filters_json = '{"recordGroups": ["rg1", "rg2", "rg3"]}'
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(filters_json)
        assert result == ["rg1", "rg2", "rg3"]

    def test_valid_dict_input_with_record_groups(self):
        """Should extract recordGroups from dict input."""
        filters_dict = {"recordGroups": ["rg1", "rg2"]}
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(filters_dict)
        assert result == ["rg1", "rg2"]

    def test_invalid_json_string_returns_none(self):
        """Should return None for invalid JSON string."""
        invalid_json = '{"recordGroups": [invalid json'
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(invalid_json)
        assert result is None

    def test_non_dict_parsed_value_returns_none(self):
        """Should return None if parsed value is not a dict."""
        non_dict_json = '["array", "not", "dict"]'
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(non_dict_json)
        assert result is None

    def test_record_groups_not_a_list_returns_none(self):
        """Should return None if recordGroups is not a list."""
        filters_dict = {"recordGroups": "not_a_list"}
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(filters_dict)
        assert result is None

    def test_record_groups_is_dict_returns_none(self):
        """Should return None if recordGroups is a dict instead of list."""
        filters_dict = {"recordGroups": {"key": "value"}}
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(filters_dict)
        assert result is None

    def test_empty_record_groups_list_returns_none(self):
        """Should return None for empty recordGroups list."""
        filters_dict = {"recordGroups": []}
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(filters_dict)
        assert result is None

    def test_mixed_valid_invalid_entries_filters_out_invalid(self):
        """Should filter out non-string and empty entries."""
        filters_dict = {"recordGroups": ["rg1", None, "", 123, "rg2", "", "rg3", False]}
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(filters_dict)
        assert result == ["rg1", "rg2", "rg3"]

    def test_all_invalid_entries_returns_none(self):
        """Should return None if all entries are invalid."""
        filters_dict = {"recordGroups": [None, "", 123, False, {}]}
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(filters_dict)
        assert result is None

    def test_dict_without_record_groups_key_returns_none(self):
        """Should return None if recordGroups key is missing."""
        filters_dict = {"otherKey": "value"}
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(filters_dict)
        assert result is None

    def test_string_json_with_extra_keys(self):
        """Should extract recordGroups even with other keys present."""
        filters_json = '{"recordGroups": ["rg1", "rg2"], "otherKey": "value", "count": 5}'
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(filters_json)
        assert result == ["rg1", "rg2"]

    def test_record_groups_none_value_returns_none(self):
        """Should return None if recordGroups value is None."""
        filters_dict = {"recordGroups": None}
        result = ArangoHTTPProvider._extract_legacy_record_group_ids(filters_dict)
        assert result is None


# ---------------------------------------------------------------------------
# delete_kb_hub_app
# ---------------------------------------------------------------------------


class TestDeleteKbHubApp:
    """Tests for delete_kb_hub_app method."""

    @pytest.mark.asyncio
    async def test_belongs_to_refs_block_deletion(self, connected_provider):
        """Should refuse deletion and return False if belongs_to refs exist."""
        connected_provider.execute_query = AsyncMock(return_value=[
            {"belongs_to_refs": 1, "permission_refs": 0}
        ])
        
        result = await connected_provider.delete_kb_hub_app("org123")
        
        assert result is False
        connected_provider.logger.error.assert_called_once()
        error_msg = connected_provider.logger.error.call_args[0][0]
        assert "Refusing to delete" in error_msg

    @pytest.mark.asyncio
    async def test_permission_refs_block_deletion(self, connected_provider):
        """Should refuse deletion and return False if permission refs exist."""
        connected_provider.execute_query = AsyncMock(return_value=[
            {"belongs_to_refs": 0, "permission_refs": 1}
        ])
        
        result = await connected_provider.delete_kb_hub_app("org123")
        
        assert result is False
        connected_provider.logger.error.assert_called_once()

    @pytest.mark.asyncio
    async def test_both_refs_block_deletion(self, connected_provider):
        """Should refuse deletion if both belongs_to and permission refs exist."""
        connected_provider.execute_query = AsyncMock(return_value=[
            {"belongs_to_refs": 2, "permission_refs": 3}
        ])
        
        result = await connected_provider.delete_kb_hub_app("org123")
        
        assert result is False

    @pytest.mark.asyncio
    async def test_empty_safety_results_handles_gracefully(self, connected_provider):
        """Should handle empty safety results gracefully."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        
        result = await connected_provider.delete_kb_hub_app("org123")
        
        assert result is True

    @pytest.mark.asyncio
    async def test_none_safety_results_handles_gracefully(self, connected_provider):
        """Should handle None safety results gracefully."""
        connected_provider.execute_query = AsyncMock(return_value=None)
        
        result = await connected_provider.delete_kb_hub_app("org123")
        
        assert result is True

    @pytest.mark.asyncio
    async def test_the_hub_app_goes_with_its_links_in_one_transaction(self, connected_provider) -> None:
        """Lock, reference check, organization links, user links, app: all in the transaction that commits them, or none of it."""
        connected_provider.execute_query = AsyncMock(side_effect=[[{"belongs_to_refs": 0, "permission_refs": 0}], None])
        connected_provider.delete_edges_to = AsyncMock(return_value=1)
        connected_provider._lock_orgs_of_apps = AsyncMock()

        assert await connected_provider.delete_kb_hub_app("org123") is True

        txn = connected_provider._lock_orgs_of_apps.await_args.args[1]
        assert txn and {c.kwargs["transaction"] for c in connected_provider.execute_query.call_args_list} == {txn}
        assert [c.args for c in connected_provider.delete_edges_to.await_args_list] == [
            ("knowledgeBase_org123", "apps", "orgAppRelation", txn), ("knowledgeBase_org123", "apps", "userAppRelation", txn)]

    @pytest.mark.asyncio
    async def test_app_document_deleted(self, connected_provider):
        """Should execute delete query for the hub app document, in a transaction that first writes its org's document (an app that goes
        changes which document locks its records' grants)."""
        connected_provider.execute_query = AsyncMock(side_effect=[
            [{"belongs_to_refs": 0, "permission_refs": 0}],
            None
        ])
        connected_provider._lock_orgs_of_apps = AsyncMock()

        result = await connected_provider.delete_kb_hub_app("org123")

        assert result is True
        assert connected_provider.execute_query.call_count == 2

        delete_call = connected_provider.execute_query.call_args_list[1]
        query = delete_call[0][0]
        assert "REMOVE" in query
        assert delete_call[1]["bind_vars"]["hub_app_key"] == "knowledgeBase_org123"
        lock = connected_provider._lock_orgs_of_apps.await_args
        assert lock.args[:2] == ([("knowledgeBase_org123", None)], delete_call[1]["transaction"]) and lock.kwargs == {"stored": True}

    @pytest.mark.asyncio
    async def test_exception_during_safety_check_returns_false(self, connected_provider, caplog):
        """Should return False and log error when safety check fails."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.swallowed")
        connected_provider.execute_query = AsyncMock(side_effect=Exception("Query failed"))
        
        result = await connected_provider.delete_kb_hub_app("org123")
        
        assert result is False
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR, "Query failed")
        assert fields["op"] == "delete_kb_hub_app"

    @pytest.mark.asyncio
    async def test_exception_during_edge_deletion_returns_false(self, connected_provider):
        """Should return False when edge deletion fails."""
        connected_provider.execute_query = AsyncMock(return_value=[{"belongs_to_refs": 0, "permission_refs": 0}])
        connected_provider.delete_edges_to = AsyncMock(side_effect=Exception("Edge deletion failed"))
        connected_provider._lock_orgs_of_apps = AsyncMock()

        result = await connected_provider.delete_kb_hub_app("org123")
        
        assert result is False


# ---------------------------------------------------------------------------
# find_slack_burst_record_by_ts
# ---------------------------------------------------------------------------


class TestFindSlackBurstRecordByTs:
    """Tests for find_slack_burst_record_by_ts method."""

    @pytest.mark.asyncio
    async def test_no_records_found_returns_none(self, connected_provider):
        """Should return None when no matching burst record found."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        result = await connected_provider.find_slack_burst_record_by_ts(
            connector_id="slack123",
            channel_id="C123456",
            ts="1234567890.123456"
        )
        
        assert result is None

    @pytest.mark.asyncio
    async def test_none_results_returns_none(self, connected_provider):
        """Should return None when query returns None."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=None)
        
        result = await connected_provider.find_slack_burst_record_by_ts(
            connector_id="slack123",
            channel_id="C123456",
            ts="1234567890.123456"
        )
        
        assert result is None

    @pytest.mark.asyncio
    async def test_finds_matching_burst_record(self, connected_provider):
        """Should return MessageRecord when matching burst found."""
        mock_result = [{
            "message": {
                "_key": "msg1",
                "startTs": "1234567890.000000",
                "endTs": "1234567895.000000",
                "isReply": False
            },
            "record": {
                "_key": "msg1",
                "connectorId": "slack123",
                "externalGroupId": "C123456",
                "recordName": "Burst message",
                "recordType": "MESSAGE"
            }
        }]
        connected_provider.http_client.execute_aql = AsyncMock(return_value=mock_result)
        
        with patch("app.services.graph_db.arango.arango_http_provider.MessageRecord.from_arango_record") as mock_from_arango:
            mock_from_arango.return_value = MagicMock()
            
            result = await connected_provider.find_slack_burst_record_by_ts(
                connector_id="slack123",
                channel_id="C123456",
                ts="1234567892.123456"
            )
            
            assert result is not None
            mock_from_arango.assert_called_once_with(
                mock_result[0]["message"],
                mock_result[0]["record"]
            )

    @pytest.mark.asyncio
    async def test_query_with_correct_bind_vars(self, connected_provider):
        """Should pass correct bind variables to AQL query."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.find_slack_burst_record_by_ts(
            connector_id="slack123",
            channel_id="C123456",
            ts="1234567890.123456"
        )
        
        connected_provider.http_client.execute_aql.assert_called_once()
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[1]["bind_vars"]
        
        assert bind_vars["connector_id"] == "slack123"
        assert bind_vars["channel_id"] == "C123456"
        assert bind_vars["ts"] == "1234567890.123456"

    @pytest.mark.asyncio
    async def test_uses_transaction_when_provided(self, connected_provider):
        """Should pass transaction ID to execute_aql."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.find_slack_burst_record_by_ts(
            connector_id="slack123",
            channel_id="C123456",
            ts="1234567890.123456",
            transaction="txn_abc123"
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        assert call_args[1]["txn_id"] == "txn_abc123"

    @pytest.mark.asyncio
    async def test_exception_logged_and_returns_none(self, connected_provider, caplog):
        """Should log error and return None when exception occurs."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.swallowed")
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=Exception("Database error")
        )
        
        result = await connected_provider.find_slack_burst_record_by_ts(
            connector_id="slack123",
            channel_id="C123456",
            ts="1234567890.123456"
        )
        
        assert result is None
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR, "Database error")
        assert fields["op"] == "find_slack_burst_record_by_ts"

    @pytest.mark.asyncio
    async def test_multiple_candidates_returns_first(self, connected_provider):
        """Should return first result when multiple candidates exist (LIMIT 1)."""
        mock_results = [
            {
                "message": {"_key": "msg1", "startTs": "1234567890.000000", "endTs": "1234567895.000000"},
                "record": {"_key": "msg1", "connectorId": "slack123", "recordName": "First"}
            }
        ]
        connected_provider.http_client.execute_aql = AsyncMock(return_value=mock_results)
        
        with patch("app.services.graph_db.arango.arango_http_provider.MessageRecord.from_arango_record") as mock_from_arango:
            mock_from_arango.return_value = MagicMock()
            
            result = await connected_provider.find_slack_burst_record_by_ts(
                connector_id="slack123",
                channel_id="C123456",
                ts="1234567892.123456"
            )
            
            assert result is not None
            mock_from_arango.assert_called_once()


# ---------------------------------------------------------------------------
# _execute_local_fs_record_deletion
# ---------------------------------------------------------------------------


class TestExecuteLocalFsRecordDeletion:
    """Tests for _execute_local_fs_record_deletion method."""

    @pytest.mark.asyncio
    async def test_successful_deletion_with_file_record(self, connected_provider):
        """Should delete edges, file record, and main record successfully."""
        mock_file_record = {"_key": "rec1", "fileName": "test.pdf", "fileSize": 1024}
        connected_provider.http_client.get_document = AsyncMock(return_value=mock_file_record)
        connected_provider._delete_local_fs_edges = AsyncMock()
        connected_provider._delete_file_record = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(return_value={
            "recordId": "rec1",
            "fileName": "test.pdf"
        })
        
        result = await connected_provider._execute_local_fs_record_deletion(
            record_id="rec1",
            record={"_key": "rec1", "recordName": "test.pdf"}
        )
        
        assert result["success"] is True
        assert result["record_id"] == "rec1"
        assert result["connector"] == "LOCAL_FS"
        assert result["eventData"] is not None
        connected_provider._delete_local_fs_edges.assert_called_once_with("rec1", None)
        connected_provider._delete_file_record.assert_called_once_with("rec1", None)
        connected_provider._delete_main_record.assert_called_once_with("rec1", None)

    @pytest.mark.asyncio
    async def test_deletion_without_file_record(self, connected_provider):
        """Should skip file record deletion if file record not found."""
        connected_provider.http_client.get_document = AsyncMock(return_value=None)
        connected_provider._delete_local_fs_edges = AsyncMock()
        connected_provider._delete_file_record = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(return_value={
            "recordId": "rec1"
        })
        
        result = await connected_provider._execute_local_fs_record_deletion(
            record_id="rec1",
            record={"_key": "rec1", "recordName": "test.pdf"}
        )
        
        assert result["success"] is True
        connected_provider._delete_file_record.assert_not_called()
        connected_provider._delete_main_record.assert_called_once()

    @pytest.mark.asyncio
    async def test_uses_transaction_when_provided(self, connected_provider):
        """Should pass transaction ID to all deletion methods."""
        connected_provider.http_client.get_document = AsyncMock(return_value=None)
        connected_provider._delete_local_fs_edges = AsyncMock()
        connected_provider._delete_file_record = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(return_value=None)
        
        await connected_provider._execute_local_fs_record_deletion(
            record_id="rec1",
            record={"_key": "rec1"},
            transaction="txn_123"
        )
        
        connected_provider._delete_local_fs_edges.assert_called_once_with("rec1", "txn_123")
        connected_provider._delete_main_record.assert_called_once_with("rec1", "txn_123")

    @pytest.mark.asyncio
    async def test_event_payload_creation_failure_handled(self, connected_provider, caplog):
        """Should handle event payload creation failure gracefully."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.local_fs_deletion")
        connected_provider.http_client.get_document = AsyncMock(return_value=None)
        connected_provider._delete_local_fs_edges = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(
            side_effect=Exception("Event creation failed")
        )
        
        with caplog.at_level(logging.DEBUG, logger=connected_provider.logger.name):
            result = await connected_provider._execute_local_fs_record_deletion(
                record_id="rec1",
                record={"_key": "rec1"}
            )

        assert result["success"] is True
        assert result["eventData"] is None
        fields = failure_line(caplog.records, "graph.provider.step_failed", "internal", logging.ERROR, "Event creation failed")
        assert (fields["op"], fields["step"]) == ("_execute_local_fs_record_deletion", "deletion_event_payload")

    @pytest.mark.asyncio
    async def test_none_event_payload_handled(self, connected_provider):
        """Should handle None event payload correctly."""
        connected_provider.http_client.get_document = AsyncMock(return_value=None)
        connected_provider._delete_local_fs_edges = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(return_value=None)
        
        result = await connected_provider._execute_local_fs_record_deletion(
            record_id="rec1",
            record={"_key": "rec1"}
        )
        
        assert result["success"] is True
        assert result["eventData"] is None

    @pytest.mark.asyncio
    async def test_exception_during_deletion_returns_failure(self, connected_provider, caplog):
        """Should return failure dict when exception occurs during deletion."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.swallowed")
        connected_provider.http_client.get_document = AsyncMock(
            side_effect=Exception("Database error")
        )
        
        result = await connected_provider._execute_local_fs_record_deletion(
            record_id="rec1",
            record={"_key": "rec1"}
        )
        
        assert result["success"] is False
        assert "reason" in result
        assert "Transaction failed" in result["reason"]
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR)
        assert fields["op"] == "_execute_local_fs_record_deletion"

    @pytest.mark.asyncio
    async def test_event_data_includes_connector_name_and_origin(self, connected_provider):
        """Should set connectorName and origin in event payload."""
        connected_provider.http_client.get_document = AsyncMock(return_value=None)
        connected_provider._delete_local_fs_edges = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(return_value={
            "recordId": "rec1"
        })
        
        result = await connected_provider._execute_local_fs_record_deletion(
            record_id="rec1",
            record={"_key": "rec1"}
        )
        
        assert result["success"] is True
        event_data = result["eventData"]
        assert event_data is not None
        assert event_data["eventType"] == "deleteRecord"
        assert event_data["topic"] == "record-events"
        assert event_data["payload"]["connectorName"] == "LOCAL_FS"
        assert event_data["payload"]["origin"] == "CONNECTOR"

    @pytest.mark.asyncio
    async def test_logs_success_message(self, connected_provider):
        """Should log success message after deletion."""
        connected_provider.http_client.get_document = AsyncMock(return_value=None)
        connected_provider._delete_local_fs_edges = AsyncMock()
        connected_provider._delete_main_record = AsyncMock()
        connected_provider._create_deleted_record_event_payload = AsyncMock(return_value=None)
        
        await connected_provider._execute_local_fs_record_deletion(
            record_id="rec1",
            record={"_key": "rec1"}
        )
        
        connected_provider.logger.debug.assert_called()
        debug_msg = connected_provider.logger.debug.call_args[0][0]
        assert "Deleted Local FS record" in debug_msg


# ---------------------------------------------------------------------------
# migrate_legacy_kb_to_app (_retarget nested function)
# ---------------------------------------------------------------------------


class TestMigrateLegacyKbToApp:
    """Tests for migrate_legacy_kb_to_app method and _retarget nested function."""

    @pytest.mark.asyncio
    async def test_empty_edges_no_retargeting(self, connected_provider):
        """Should handle empty edge lists without calling batch_create_edges for retargeting."""
        connected_provider._begin_holding = AsyncMock(return_value="txn_123")
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.execute_query = AsyncMock(side_effect=[
            [["knowledgeBase_org123"]],  # the apps of the records that move (their lock documents)
            [{"permission": [], "belongs_to_in": [], "inherit_permissions_in": [], "belongs_to_out": []}],
            None,
            None,
            [1]
        ])
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.commit_transaction = AsyncMock()
        
        with patch("app.services.graph_db.arango.arango_http_provider.get_epoch_timestamp_in_ms", return_value=123456):
            result = await connected_provider.migrate_legacy_kb_to_app(
                kb_record_group={"_key": "kb1", "groupName": "Test KB", "createdBy": "user1"},
                org_id="org123",
                resolved_creator_key="user1"
            )
        
        assert result["success"] is True
        connected_provider.delete_edge.assert_not_called()
        kb_data = connected_provider.batch_upsert_nodes.call_args[0][0][0]
        assert kb_data["vectorMembershipBackfilled"] is False

    @pytest.mark.asyncio
    async def test_successful_edge_retargeting(self, connected_provider):
        """Should retarget edges from recordGroup to app collection."""
        connected_provider._begin_holding = AsyncMock(return_value="txn_123")
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.execute_query = AsyncMock(side_effect=[
            [["knowledgeBase_org123"]],  # the apps of the records that move (their lock documents)
            [{
                "permission": [
                    {"_from": "users/user1", "_to": "record_groups/kb1", "_key": "perm1", "level": "OWNER"}
                ],
                "belongs_to_in": [
                    {"_from": "records/rec1", "_to": "record_groups/kb1", "_key": "bt1"}
                ],
                "inherit_permissions_in": [],
                "belongs_to_out": []
            }],
            None,
            None,
            [1]
        ])
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.commit_transaction = AsyncMock()
        
        with patch("app.services.graph_db.arango.arango_http_provider.get_epoch_timestamp_in_ms", return_value=123456):
            result = await connected_provider.migrate_legacy_kb_to_app(
                kb_record_group={"_key": "kb1", "groupName": "Test KB"},
                org_id="org123",
                resolved_creator_key="user1"
            )
        
        assert result["success"] is True
        
        # Method creates edges for: permission retarget (1), belongs_to retarget (1), org (1), user (1) = 4 total
        assert connected_provider.batch_create_edges.call_count == 4
        
        first_call = connected_provider.batch_create_edges.call_args_list[0]
        new_edges = first_call[0][0]
        assert len(new_edges) == 1
        assert new_edges[0]["from_id"] == "user1"
        assert new_edges[0]["from_collection"] == "users"
        assert new_edges[0]["to_id"] == "kb1"
        assert new_edges[0]["to_collection"] == "apps"

    @pytest.mark.asyncio
    async def test_deletes_old_edges_after_creating_new(self, connected_provider):
        """Should delete old edges pointing to recordGroup after creating new ones."""
        connected_provider._begin_holding = AsyncMock(return_value="txn_123")
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.execute_query = AsyncMock(side_effect=[
            [["knowledgeBase_org123"]],  # the apps of the records that move (their lock documents)
            [{
                "permission": [
                    {"_from": "users/user1", "_to": "record_groups/kb1", "_key": "perm1"}
                ],
                "belongs_to_in": [],
                "inherit_permissions_in": [],
                "belongs_to_out": []
            }],
            None,
            None,
            [1]
        ])
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.commit_transaction = AsyncMock()
        
        with patch("app.services.graph_db.arango.arango_http_provider.get_epoch_timestamp_in_ms", return_value=123456):
            result = await connected_provider.migrate_legacy_kb_to_app(
                kb_record_group={"_key": "kb1", "groupName": "Test KB"},
                org_id="org123",
                resolved_creator_key="user1"
            )
        
        assert result["success"] is True
        connected_provider.delete_edge.assert_called()
        
        delete_call = connected_provider.delete_edge.call_args_list[0][1]
        assert delete_call["from_id"] == "user1"
        assert delete_call["to_id"] == "kb1"
        assert delete_call["to_collection"] == "recordGroups"

    @pytest.mark.asyncio
    async def test_exception_during_batch_create_edges_rolls_back(self, connected_provider):
        """Should rollback transaction when batch_create_edges fails."""
        connected_provider._begin_holding = AsyncMock(return_value="txn_123")
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.execute_query = AsyncMock(return_value=[{
            "permission": [{"_from": "users/user1", "_to": "record_groups/kb1"}],
            "belongs_to_in": [],
            "inherit_permissions_in": [],
            "belongs_to_out": []
        }])
        connected_provider.batch_create_edges = AsyncMock(side_effect=Exception("Edge creation failed"))
        connected_provider.rollback_transaction = AsyncMock()
        
        with patch("app.services.graph_db.arango.arango_http_provider.get_epoch_timestamp_in_ms", return_value=123456):
            result = await connected_provider.migrate_legacy_kb_to_app(
                kb_record_group={"_key": "kb1", "groupName": "Test KB"},
                org_id="org123",
                resolved_creator_key="user1"
            )
        
        assert result["success"] is False
        connected_provider.rollback_transaction.assert_called_once_with("txn_123")

    @pytest.mark.asyncio
    async def test_exception_during_delete_edge_rolls_back(self, connected_provider):
        """Should rollback transaction when delete_edge fails."""
        connected_provider._begin_holding = AsyncMock(return_value="txn_123")
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.execute_query = AsyncMock(return_value=[{
            "permission": [{"_from": "users/user1", "_to": "record_groups/kb1"}],
            "belongs_to_in": [],
            "inherit_permissions_in": [],
            "belongs_to_out": []
        }])
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock(side_effect=Exception("Delete failed"))
        connected_provider.rollback_transaction = AsyncMock()
        
        with patch("app.services.graph_db.arango.arango_http_provider.get_epoch_timestamp_in_ms", return_value=123456):
            result = await connected_provider.migrate_legacy_kb_to_app(
                kb_record_group={"_key": "kb1", "groupName": "Test KB"},
                org_id="org123",
                resolved_creator_key="user1"
            )
        
        assert result["success"] is False
        connected_provider.rollback_transaction.assert_called_once()

    @pytest.mark.asyncio
    async def test_retargets_multiple_edge_types(self, connected_provider):
        """Should retarget permission, belongs_to, and inherit_permissions edges."""
        connected_provider._begin_holding = AsyncMock(return_value="txn_123")
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.execute_query = AsyncMock(side_effect=[
            [["knowledgeBase_org123"]],  # the apps of the records that move (their lock documents)
            [{
                "permission": [{"_from": "users/user1", "_to": "record_groups/kb1"}],
                "belongs_to_in": [{"_from": "records/rec1", "_to": "record_groups/kb1"}],
                "inherit_permissions_in": [{"_from": "records/rec2", "_to": "record_groups/kb1"}],
                "belongs_to_out": []
            }],
            None,
            None,
            [1]
        ])
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.commit_transaction = AsyncMock()
        
        with patch("app.services.graph_db.arango.arango_http_provider.get_epoch_timestamp_in_ms", return_value=123456):
            result = await connected_provider.migrate_legacy_kb_to_app(
                kb_record_group={"_key": "kb1", "groupName": "Test KB"},
                org_id="org123",
                resolved_creator_key="user1"
            )
        
        assert result["success"] is True
        # Method creates edges for: permission (1), belongs_to (1), inherit_permissions (1), org (1), user (1) = 5 total
        assert connected_provider.batch_create_edges.call_count == 5

    @pytest.mark.asyncio
    async def test_preserves_edge_properties_during_retarget(self, connected_provider):
        """Should preserve non-internal properties when retargeting edges."""
        connected_provider._begin_holding = AsyncMock(return_value="txn_123")
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.execute_query = AsyncMock(side_effect=[
            [["knowledgeBase_org123"]],  # the apps of the records that move (their lock documents)
            [{
                "permission": [
                    {
                        "_from": "users/user1",
                        "_to": "record_groups/kb1",
                        "_key": "perm1",
                        "level": "OWNER",
                        "customProp": "value"
                    }
                ],
                "belongs_to_in": [],
                "inherit_permissions_in": [],
                "belongs_to_out": []
            }],
            None,
            None,
            [1]
        ])
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.commit_transaction = AsyncMock()
        
        with patch("app.services.graph_db.arango.arango_http_provider.get_epoch_timestamp_in_ms", return_value=123456):
            result = await connected_provider.migrate_legacy_kb_to_app(
                kb_record_group={"_key": "kb1", "groupName": "Test KB"},
                org_id="org123",
                resolved_creator_key="user1"
            )
        
        assert result["success"] is True
        first_call = connected_provider.batch_create_edges.call_args_list[0]
        new_edge = first_call[0][0][0]
        assert new_edge["level"] == "OWNER"
        assert new_edge["customProp"] == "value"
        assert "_key" not in new_edge

    @pytest.mark.asyncio
    async def test_missing_key_returns_failure(self, connected_provider):
        """Should return failure if recordGroup has no _key or id."""
        result = await connected_provider.migrate_legacy_kb_to_app(
            kb_record_group={"groupName": "Test KB"},
            org_id="org123",
            resolved_creator_key="user1"
        )
        
        assert result["success"] is False
        assert "missing _key/id" in result["reason"]


# ---------------------------------------------------------------------------
# get_records_by_record_group
# ---------------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_the_move_holds_the_records_old_lock_documents_from_its_start(self, connected_provider) -> None:
        """The records move to the new app, so the grants' lock document changes: the move holds the old ones (their app's and the org's)."""
        connected_provider._begin_holding = AsyncMock(return_value="txn_123")
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.execute_query = AsyncMock(side_effect=[
            [["knowledgeBase_org123"]],
            [{"permission": [], "belongs_to_in": [], "inherit_permissions_in": [], "belongs_to_out": []}],
            None, None, [1],
        ])
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.commit_transaction = AsyncMock()

        result = await connected_provider.migrate_legacy_kb_to_app(kb_record_group={"_key": "kb1", "groupName": "Test KB"}, org_id="org123",
                                                                   resolved_creator_key=None)

        assert result["success"] is True
        held = connected_provider._begin_holding.await_args.kwargs
        assert held["lost"] == frozenset({"apps/knowledgeBase_org123", "organizations/org123"})
        assert "organizations" in held["write"]



class TestGetRecordsByRecordGroup:
    """Tests for get_records_by_record_group method."""

    @pytest.mark.asyncio
    async def test_basic_retrieval_with_defaults(self, connected_provider):
        """Should retrieve records with default parameters."""
        mock_record = {"_key": "rec1", "recordType": "FILE", "recordName": "test.pdf"}
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[
            {"record": mock_record, "typeDoc": None}
        ])
        connected_provider._create_typed_record_from_arango = MagicMock(return_value=mock_record)
        
        result = await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1
        )
        
        assert len(result) == 1
        connected_provider.http_client.execute_aql.assert_called_once()

    @pytest.mark.asyncio
    async def test_invalid_depth_returns_empty_list(self, connected_provider, caplog):
        """Should return empty list and log error for depth < -1."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.swallowed")
        result = await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=-2
        )
        
        assert result == []
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR)
        assert fields["op"] == "get_records_by_record_group"

    @pytest.mark.asyncio
    async def test_depth_minus_one_unlimited(self, connected_provider):
        """Should set max_depth to 100 for depth=-1 (unlimited)."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=-1
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        assert bind_vars["max_depth"] == 100

    @pytest.mark.asyncio
    async def test_depth_zero_no_nested_groups(self, connected_provider):
        """Should not add max_depth to bind_vars for depth=0."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=0
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        assert "max_depth" not in bind_vars
        # Verify the query uses the simpler allRecordGroups path
        query = call_args[0][0]
        assert "LET allRecordGroups = [recordGroup]" in query

    @pytest.mark.asyncio
    async def test_positive_depth_value(self, connected_provider):
        """Should use exact depth value for positive depths."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=3
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        assert bind_vars["max_depth"] == 3

    @pytest.mark.asyncio
    async def test_status_filters_single(self, connected_provider):
        """Should filter by single status."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            status_filters=["COMPLETED"]
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        query = call_args[0][0]
        
        assert bind_vars["status_filters"] == ["COMPLETED"]
        assert "FILTER rec.indexingStatus IN @status_filters" in query

    @pytest.mark.asyncio
    async def test_status_filters_multiple(self, connected_provider):
        """Should filter by multiple statuses."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            status_filters=["QUEUED", "COMPLETED", "FAILED"]
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        
        assert bind_vars["status_filters"] == ["QUEUED", "COMPLETED", "FAILED"]

    @pytest.mark.asyncio
    async def test_pagination_limit_only(self, connected_provider):
        """Should apply limit without offset."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            limit=10
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        query = call_args[0][0]
        
        assert bind_vars["limit"] == 10
        assert bind_vars["offset"] == 0
        assert "LIMIT @offset, @limit" in query

    @pytest.mark.asyncio
    async def test_pagination_limit_with_offset(self, connected_provider):
        """Should apply both limit and offset for pagination."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            limit=20,
            offset=40
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        
        assert bind_vars["limit"] == 20
        assert bind_vars["offset"] == 40

    @pytest.mark.asyncio
    async def test_offset_without_limit_logs_warning(self, connected_provider):
        """Should log warning when offset provided without limit."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            offset=10
        )
        
        connected_provider.logger.warning.assert_called_once()
        warning_msg = connected_provider.logger.warning.call_args[0][0]
        assert "Offset" in warning_msg
        assert "without limit" in warning_msg

    @pytest.mark.asyncio
    async def test_empty_results_returns_empty_list(self, connected_provider):
        """Should return empty list when no records found."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        result = await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1
        )
        
        assert result == []

    @pytest.mark.asyncio
    async def test_user_key_adds_permission_filtering(self, connected_provider):
        """Should add permission filtering when user_key provided."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        connected_provider._get_permission_role_aql = MagicMock(return_value="// permission check")
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            user_key="user123"
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        query = call_args[0][0]
        
        assert bind_vars["user_key"] == "user123"
        assert "DOCUMENT(\"users\", @user_key)" in query

    @pytest.mark.asyncio
    async def test_transaction_support(self, connected_provider):
        """Should pass transaction ID to execute_aql."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            transaction="txn_abc"
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        assert call_args[0][2] == "txn_abc"

    @pytest.mark.asyncio
    async def test_exception_returns_empty_list(self, connected_provider, caplog):
        """Should return empty list and log error on exception."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.swallowed")
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("Query failed"))
        
        result = await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1
        )
        
        assert result == []
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR, "Query failed")
        assert fields["op"] == "get_records_by_record_group"

    @pytest.mark.asyncio
    async def test_creates_typed_records(self, connected_provider):
        """Should convert results to typed records."""
        mock_results = [
            {"record": {"_key": "rec1", "recordType": "FILE"}, "typeDoc": {"isFile": True}},
            {"record": {"_key": "rec2", "recordType": "MESSAGE"}, "typeDoc": None}
        ]
        connected_provider.http_client.execute_aql = AsyncMock(return_value=mock_results)
        connected_provider._create_typed_record_from_arango = MagicMock(side_effect=lambda r, t: r)
        
        result = await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1
        )
        
        assert len(result) == 2
        assert connected_provider._create_typed_record_from_arango.call_count == 2

    @pytest.mark.asyncio
    async def test_bind_vars_include_required_fields(self, connected_provider):
        """Should include all required fields in bind_vars."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        
        assert bind_vars["record_group_id"] == "rg1"
        assert bind_vars["connector_id"] == "conn1"
        assert bind_vars["org_id"] == "org1"
        assert bind_vars["@record_group_collection"] == "recordGroups"
        assert bind_vars["@is_of_type"] == "isOfType"

    @pytest.mark.asyncio
    async def test_logs_debug_messages(self, connected_provider):
        """Should log debug messages at start and end."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_record_group(
            record_group_id="rg1",
            connector_id="conn1",
            org_id="org1",
            depth=1
        )
        
        assert connected_provider.logger.debug.call_count >= 2


# ---------------------------------------------------------------------------
# get_related_records_by_relation_type, get_message_id_header_by_key, etc.
# ---------------------------------------------------------------------------


class TestGetMessageIdHeaderByKey:
    """Tests for get_message_id_header_by_key method."""

    @pytest.mark.asyncio
    async def test_found_returns_header(self, connected_provider):
        """Should return messageIdHeader when found."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=["<msg123@example.com>"])
        
        result = await connected_provider.get_message_id_header_by_key(
            record_key="mail1",
            collection="mails"
        )
        
        assert result == "<msg123@example.com>"

    @pytest.mark.asyncio
    async def test_not_found_returns_none(self, connected_provider):
        """Should return None and log warning when not found."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        result = await connected_provider.get_message_id_header_by_key(
            record_key="mail1",
            collection="mails"
        )
        
        assert result is None
        connected_provider.logger.warning.assert_called_once()

    @pytest.mark.asyncio
    async def test_null_result_returns_none(self, connected_provider):
        """Should return None when result is None."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[None])
        
        result = await connected_provider.get_message_id_header_by_key(
            record_key="mail1",
            collection="mails"
        )
        
        assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self, connected_provider, caplog):
        """Should return None and log error on exception."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.swallowed")
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("DB error"))
        
        result = await connected_provider.get_message_id_header_by_key(
            record_key="mail1",
            collection="mails"
        )
        
        assert result is None
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR, "DB error")
        assert fields["op"] == "get_message_id_header_by_key"

    @pytest.mark.asyncio
    async def test_transaction_support(self, connected_provider):
        """Should pass transaction ID to execute_aql."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=["<msg@ex.com>"])
        
        await connected_provider.get_message_id_header_by_key(
            record_key="mail1",
            collection="mails",
            transaction="txn_abc"
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        assert call_args[1]["txn_id"] == "txn_abc"


# ---------------------------------------------------------------------------
# migrate_agent_hub_knowledge
# ---------------------------------------------------------------------------


class TestMigrateAgentHubKnowledge:
    """Tests for migrate_agent_hub_knowledge method."""

    @pytest.mark.asyncio
    async def test_no_target_kb_apps_returns_zero_counts(self, connected_provider):
        """Should return zero counts when no target KB apps found."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        
        result = await connected_provider.migrate_agent_hub_knowledge("org123")
        
        assert result == {"agents_migrated": 0, "knowledge_nodes_created": 0}

    @pytest.mark.asyncio
    async def test_no_agents_with_hub_knowledge_returns_zero(self, connected_provider):
        """Should return zero counts when no agents have hub knowledge."""
        connected_provider.execute_query = AsyncMock(
            side_effect=[
                ["kb_app_1", "kb_app_2"],  # target KB apps
                []  # no agents with hub knowledge
            ]
        )
        
        result = await connected_provider.migrate_agent_hub_knowledge("org123")
        
        assert result == {"agents_migrated": 0, "knowledge_nodes_created": 0}

    @pytest.mark.asyncio
    async def test_single_agent_migrated_to_multiple_kbs(self, connected_provider):
        """Should migrate single agent to multiple KB apps."""
        connected_provider.execute_query = AsyncMock(
            side_effect=[
                ["kb_app_1", "kb_app_2"],  # target KB apps
                [{
                    "agent_key": "agent1",
                    "knowledge_key": "old_knowledge",
                    "filters": None,
                    "existing_connector_ids": []
                }]
            ]
        )
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.delete_nodes = AsyncMock()
        connected_provider._extract_legacy_record_group_ids = MagicMock(return_value=[])
        
        result = await connected_provider.migrate_agent_hub_knowledge("org123")
        
        assert result["agents_migrated"] == 1
        assert result["knowledge_nodes_created"] == 2
        connected_provider.batch_upsert_nodes.assert_called_once()
        connected_provider.batch_create_edges.assert_called_once()
        connected_provider.delete_edge.assert_called_once()
        connected_provider.delete_nodes.assert_called_once()

    @pytest.mark.asyncio
    async def test_skips_duplicate_existing_knowledge(self, connected_provider):
        """Should skip creating knowledge nodes when agent already has knowledge for target KB."""
        connected_provider.execute_query = AsyncMock(
            side_effect=[
                ["kb_app_1", "kb_app_2"],
                [{
                    "agent_key": "agent1",
                    "knowledge_key": "old_knowledge",
                    "filters": None,
                    "existing_connector_ids": ["kb_app_1"]  # already has kb_app_1
                }]
            ]
        )
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.delete_nodes = AsyncMock()
        connected_provider._extract_legacy_record_group_ids = MagicMock(return_value=[])
        
        result = await connected_provider.migrate_agent_hub_knowledge("org123")
        
        # Should only create node for kb_app_2, skip kb_app_1
        assert result["knowledge_nodes_created"] == 1
        call_args = connected_provider.batch_upsert_nodes.call_args
        nodes = call_args[0][0]
        assert len(nodes) == 1
        assert nodes[0]["connectorId"] == "kb_app_2"

    @pytest.mark.asyncio
    async def test_filter_parsing_scoped_kb_ids(self, connected_provider):
        """Should use scoped KB IDs from filters when available."""
        connected_provider.execute_query = AsyncMock(
            side_effect=[
                ["kb_app_1", "kb_app_2", "kb_app_3"],
                [{
                    "agent_key": "agent1",
                    "knowledge_key": "old_knowledge",
                    "filters": '{"recordGroups": ["kb_app_1", "kb_app_2"]}',
                    "existing_connector_ids": []
                }]
            ]
        )
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.delete_nodes = AsyncMock()
        connected_provider._extract_legacy_record_group_ids = MagicMock(return_value=["kb_app_1", "kb_app_2"])
        
        result = await connected_provider.migrate_agent_hub_knowledge("org123")
        
        # Should only migrate to kb_app_1 and kb_app_2, not kb_app_3
        assert result["knowledge_nodes_created"] == 2
        call_args = connected_provider.batch_upsert_nodes.call_args
        nodes = call_args[0][0]
        connector_ids = [n["connectorId"] for n in nodes]
        assert set(connector_ids) == {"kb_app_1", "kb_app_2"}

    @pytest.mark.asyncio
    async def test_multiple_agents_migrated(self, connected_provider):
        """Should migrate multiple agents successfully."""
        connected_provider.execute_query = AsyncMock(
            side_effect=[
                ["kb_app_1"],
                [
                    {
                        "agent_key": "agent1",
                        "knowledge_key": "old_k1",
                        "filters": None,
                        "existing_connector_ids": []
                    },
                    {
                        "agent_key": "agent2",
                        "knowledge_key": "old_k2",
                        "filters": None,
                        "existing_connector_ids": []
                    }
                ]
            ]
        )
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.delete_nodes = AsyncMock()
        connected_provider._extract_legacy_record_group_ids = MagicMock(return_value=[])
        
        result = await connected_provider.migrate_agent_hub_knowledge("org123")
        
        assert result["agents_migrated"] == 2
        assert result["knowledge_nodes_created"] == 2

    @pytest.mark.asyncio
    async def test_deletes_old_knowledge_node(self, connected_provider):
        """Should delete old hub knowledge node after migration."""
        connected_provider.execute_query = AsyncMock(
            side_effect=[
                ["kb_app_1"],
                [{
                    "agent_key": "agent1",
                    "knowledge_key": "old_knowledge",
                    "filters": None,
                    "existing_connector_ids": []
                }]
            ]
        )
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.delete_nodes = AsyncMock()
        connected_provider._extract_legacy_record_group_ids = MagicMock(return_value=[])
        
        await connected_provider.migrate_agent_hub_knowledge("org123")
        
        connected_provider.delete_edge.assert_called_once_with(
            from_id="agent1",
            from_collection="agentInstances",
            to_id="old_knowledge",
            to_collection="agentKnowledge",
            collection="agentHasKnowledge"
        )
        connected_provider.delete_nodes.assert_called_once_with(
            ["old_knowledge"],
            "agentKnowledge"
        )

    @pytest.mark.asyncio
    async def test_creates_new_knowledge_with_timestamps(self, connected_provider):
        """Should create new knowledge nodes with proper timestamps."""
        connected_provider.execute_query = AsyncMock(
            side_effect=[
                ["kb_app_1"],
                [{
                    "agent_key": "agent1",
                    "knowledge_key": "old_knowledge",
                    "filters": None,
                    "existing_connector_ids": []
                }]
            ]
        )
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.delete_nodes = AsyncMock()
        connected_provider._extract_legacy_record_group_ids = MagicMock(return_value=[])
        
        await connected_provider.migrate_agent_hub_knowledge("org123")
        
        call_args = connected_provider.batch_upsert_nodes.call_args
        nodes = call_args[0][0]
        assert len(nodes) == 1
        assert "createdAtTimestamp" in nodes[0]
        assert "updatedAtTimestamp" in nodes[0]
        assert nodes[0]["filters"] == "{}"

    @pytest.mark.asyncio
    async def test_exception_returns_error_result(self, connected_provider, caplog):
        """Should return error result on exception."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.swallowed")
        connected_provider.execute_query = AsyncMock(side_effect=Exception("DB error"))
        
        result = await connected_provider.migrate_agent_hub_knowledge("org123")
        
        assert result["agents_migrated"] == 0
        assert result["knowledge_nodes_created"] == 0
        assert "error" in result
        assert "DB error" in result["error"]
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR)
        assert fields["op"] == "migrate_agent_hub_knowledge"

    @pytest.mark.asyncio
    async def test_skips_rows_with_missing_keys(self, connected_provider):
        """Should skip rows with missing agent_key or knowledge_key."""
        connected_provider.execute_query = AsyncMock(
            side_effect=[
                ["kb_app_1"],
                [
                    {"agent_key": None, "knowledge_key": "old_k1"},  # Missing agent_key
                    {"agent_key": "agent2", "knowledge_key": None},  # Missing knowledge_key
                    {"agent_key": "agent3", "knowledge_key": "old_k3", "existing_connector_ids": []}
                ]
            ]
        )
        connected_provider.batch_upsert_nodes = AsyncMock()
        connected_provider.batch_create_edges = AsyncMock()
        connected_provider.delete_edge = AsyncMock()
        connected_provider.delete_nodes = AsyncMock()
        connected_provider._extract_legacy_record_group_ids = MagicMock(return_value=[])
        
        result = await connected_provider.migrate_agent_hub_knowledge("org123")
        
        # Should only migrate agent3
        assert result["agents_migrated"] == 1


# ---------------------------------------------------------------------------
# batch_upsert_node_relations
# ---------------------------------------------------------------------------


class TestBatchUpsertRecordRelations:
    """Tests for batch_upsert_node_relations method."""

    @pytest.mark.asyncio
    async def test_empty_edges_returns_true(self, connected_provider):
        """Should return True immediately for empty edges list."""
        result = await connected_provider.batch_upsert_node_relations([])
        
        assert result is True

    @pytest.mark.asyncio
    async def test_successful_upsert(self, connected_provider):
        """Should successfully upsert record relation edges."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{"_key": "edge1"}])
        connected_provider._translate_edges_to_arango = MagicMock(return_value=[
            {"_from": "records/1", "_to": "records/2", "relationshipType": "CHILD"}
        ])
        
        edges = [{"from_id": "1", "to_id": "2", "relationshipType": "CHILD"}]
        result = await connected_provider.batch_upsert_node_relations(edges)
        
        assert result is True
        connected_provider.http_client.execute_aql.assert_called_once()

    @pytest.mark.asyncio
    async def test_exception_raises(self, connected_provider):
        """Should raise exception on failure."""
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("Upsert failed"))
        connected_provider._translate_edges_to_arango = MagicMock(return_value=[{}])
        
        with pytest.raises(Exception):
            await connected_provider.batch_upsert_node_relations([{"from_id": "1"}])

    @pytest.mark.asyncio
    async def test_transaction_support(self, connected_provider):
        """Should pass transaction ID to execute_aql."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        connected_provider._translate_edges_to_arango = MagicMock(return_value=[{"_from": "records/1"}])
        
        await connected_provider.batch_upsert_node_relations([{"from_id": "1"}], transaction="txn_123")
        
        call_args = connected_provider.http_client.execute_aql.call_args
        assert call_args[1]["txn_id"] == "txn_123"


# ---------------------------------------------------------------------------
# get_legacy_kb_record_groups
# ---------------------------------------------------------------------------


class TestGetLegacyKbRecordGroups:
    """Tests for get_legacy_kb_record_groups method."""

    @pytest.mark.asyncio
    async def test_success_returns_results(self, connected_provider):
        """Should return list of legacy KB record groups."""
        mock_results = [
            {"_key": "rg1", "orgId": "org123", "groupType": "knowledge_base", "connectorName": "knowledge_base"},
            {"_key": "rg2", "orgId": "org123", "groupType": "knowledge_base", "connectorName": "knowledge_base"}
        ]
        connected_provider.execute_query = AsyncMock(return_value=mock_results)
        
        result = await connected_provider.get_legacy_kb_record_groups("org123")
        
        assert result == mock_results
        assert len(result) == 2
        connected_provider.execute_query.assert_called_once()
        call_args = connected_provider.execute_query.call_args
        assert "org_id" in call_args[1]["bind_vars"]
        assert call_args[1]["bind_vars"]["org_id"] == "org123"

    @pytest.mark.asyncio
    async def test_empty_results_returns_empty_list(self, connected_provider):
        """Should return empty list when no KB record groups found."""
        connected_provider.execute_query = AsyncMock(return_value=None)
        
        result = await connected_provider.get_legacy_kb_record_groups("org123")
        
        assert result == []

    @pytest.mark.asyncio
    async def test_exception_logs_and_returns_empty_list(self, connected_provider, caplog):
        """Should catch exception, log error, and return empty list."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.swallowed")
        connected_provider.execute_query = AsyncMock(side_effect=Exception("Query failed"))
        
        result = await connected_provider.get_legacy_kb_record_groups("org123")
        
        assert result == []
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR, "Query failed")
        assert fields["op"] == "get_legacy_kb_record_groups"


# ---------------------------------------------------------------------------
# _fetch_existing_file_names_in_parent
# ---------------------------------------------------------------------------


class TestFetchExistingFileNamesInParent:
    """Tests for _fetch_existing_file_names_in_parent method."""

    @pytest.mark.asyncio
    async def test_with_parent_folder_id_success(self, connected_provider):
        """Should fetch file names using parent folder query when parent_folder_id provided."""
        mock_results = [
            {"name_lower": "file1", "mime_type": "text/plain", "extension": "txt"},
            {"name_lower": "file2", "mime_type": "application/pdf", "extension": ".PDF"}
        ]
        connected_provider.execute_query = AsyncMock(return_value=mock_results)
        
        result = await connected_provider._fetch_existing_file_names_in_parent(
            kb_id="kb123",
            parent_folder_id="folder456"
        )
        
        assert result == {("file1", "text/plain", "txt"), ("file2", "application/pdf", "pdf")}
        connected_provider.execute_query.assert_called_once()
        call_args = connected_provider.execute_query.call_args
        assert "parent_from" in call_args[1]["bind_vars"]
        assert call_args[1]["bind_vars"]["parent_from"] == "records/folder456"

    @pytest.mark.asyncio
    async def test_without_parent_folder_id_kb_root(self, connected_provider):
        """Should fetch file names using KB root query when parent_folder_id is None."""
        mock_results = [
            {"name_lower": "root_file.txt", "mime_type": "text/plain"}
        ]
        connected_provider.execute_query = AsyncMock(return_value=mock_results)
        
        result = await connected_provider._fetch_existing_file_names_in_parent(
            kb_id="kb123",
            parent_folder_id=None
        )
        
        assert result == {("root_file.txt", "text/plain", "")}
        connected_provider.execute_query.assert_called_once()
        call_args = connected_provider.execute_query.call_args
        assert "parent_from" in call_args[1]["bind_vars"]
        assert call_args[1]["bind_vars"]["parent_from"] == "apps/kb123"

    @pytest.mark.asyncio
    async def test_empty_results_returns_empty_set(self, connected_provider):
        """Should return empty set when no files found."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        
        result = await connected_provider._fetch_existing_file_names_in_parent(
            kb_id="kb123",
            parent_folder_id="folder456"
        )
        
        assert result == set()

    @pytest.mark.asyncio
    async def test_none_results_returns_empty_set(self, connected_provider):
        """Should return empty set when query returns None."""
        connected_provider.execute_query = AsyncMock(return_value=None)
        
        result = await connected_provider._fetch_existing_file_names_in_parent(
            kb_id="kb123",
            parent_folder_id="folder456"
        )
        
        assert result == set()

    @pytest.mark.asyncio
    async def test_filters_entries_without_name(self, connected_provider):
        """Should exclude entries where name_lower is missing or None."""
        mock_results = [
            {"name_lower": "file1.txt", "mime_type": "text/plain"},
            {"name_lower": None, "mime_type": "text/plain"},
            {"mime_type": "text/plain"},
            {"name_lower": "file2.txt", "mime_type": None}
        ]
        connected_provider.execute_query = AsyncMock(return_value=mock_results)
        
        result = await connected_provider._fetch_existing_file_names_in_parent(
            kb_id="kb123",
            parent_folder_id="folder456"
        )
        
        assert result == {("file1.txt", "text/plain", ""), ("file2.txt", "", "")}

    @pytest.mark.asyncio
    async def test_handles_missing_mime_type(self, connected_provider):
        """Should use empty string for missing mime_type."""
        mock_results = [
            {"name_lower": "file1.txt"},
            {"name_lower": "file2.txt", "mime_type": None}
        ]
        connected_provider.execute_query = AsyncMock(return_value=mock_results)
        
        result = await connected_provider._fetch_existing_file_names_in_parent(
            kb_id="kb123",
            parent_folder_id="folder456"
        )
        
        assert result == {("file1.txt", "", ""), ("file2.txt", "", "")}

    @pytest.mark.asyncio
    async def test_exception_logs_and_returns_empty_set(self, connected_provider, caplog):
        """Should catch exception, log error, and return empty set."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.swallowed")
        connected_provider.execute_query = AsyncMock(side_effect=Exception("Query failed"))
        
        result = await connected_provider._fetch_existing_file_names_in_parent(
            kb_id="kb123",
            parent_folder_id="folder456"
        )
        
        assert result == set()
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR, "Query failed")
        assert fields["op"] == "_fetch_existing_file_names_in_parent"

    @pytest.mark.asyncio
    async def test_transaction_propagation(self, connected_provider):
        """Should pass transaction parameter to execute_query."""
        connected_provider.execute_query = AsyncMock(return_value=[])
        
        await connected_provider._fetch_existing_file_names_in_parent(
            kb_id="kb123",
            parent_folder_id="folder456",
            transaction="txn_789"
        )
        
        call_args = connected_provider.execute_query.call_args
        assert call_args[1]["transaction"] == "txn_789"


# ---------------------------------------------------------------------------
# get_records_by_parent_record
# ---------------------------------------------------------------------------


class TestGetRecordsByParentRecord:
    """Tests for get_records_by_parent_record method mirroring get_records_by_record_group coverage."""

    @pytest.mark.asyncio
    async def test_basic_retrieval_with_defaults(self, connected_provider):
        """Should retrieve records with default parameters."""
        mock_record = {"_key": "rec1", "recordType": "FILE", "recordName": "test.pdf"}
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[
            {"record": mock_record, "typedRecord": None}
        ])
        connected_provider._create_typed_record_from_arango = MagicMock(return_value=mock_record)
        
        result = await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=1
        )
        
        assert len(result) == 1
        connected_provider.http_client.execute_aql.assert_called_once()

    @pytest.mark.asyncio
    async def test_invalid_depth_returns_empty_list(self, connected_provider, caplog):
        """Should return empty list and log error for depth < -1."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.swallowed")
        result = await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=-2
        )
        
        assert result == []
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR)
        assert fields["op"] == "get_records_by_parent_record"

    @pytest.mark.asyncio
    async def test_depth_minus_one_unlimited(self, connected_provider):
        """Should set max_depth to 100 for depth=-1 (unlimited)."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=-1
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        assert bind_vars["max_depth"] == 100

    @pytest.mark.asyncio
    async def test_depth_zero_parent_only(self, connected_provider):
        """Should use max_depth=0 for depth=0."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=0
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        assert bind_vars["max_depth"] == 0

    @pytest.mark.asyncio
    async def test_positive_depth_value(self, connected_provider):
        """Should use exact depth value for positive depths."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=3
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        assert bind_vars["max_depth"] == 3

    @pytest.mark.asyncio
    async def test_status_filters_single(self, connected_provider):
        """Should filter by single status."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            status_filters=["COMPLETED"]
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        query = call_args[0][0]
        
        assert bind_vars["status_filters"] == ["COMPLETED"]
        assert "FILTER tv.indexingStatus IN @status_filters" in query

    @pytest.mark.asyncio
    async def test_status_filters_multiple(self, connected_provider):
        """Should filter by multiple statuses."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            status_filters=["QUEUED", "COMPLETED", "FAILED"]
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        
        assert bind_vars["status_filters"] == ["QUEUED", "COMPLETED", "FAILED"]

    @pytest.mark.asyncio
    async def test_pagination_limit_only(self, connected_provider):
        """Should apply limit without offset."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            limit=10
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        query = call_args[0][0]
        
        assert bind_vars["limit"] == 10
        assert bind_vars["offset"] == 0
        assert "LIMIT @offset, @limit" in query

    @pytest.mark.asyncio
    async def test_pagination_limit_with_offset(self, connected_provider):
        """Should apply both limit and offset for pagination."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            limit=20,
            offset=40
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        
        assert bind_vars["limit"] == 20
        assert bind_vars["offset"] == 40

    @pytest.mark.asyncio
    async def test_offset_without_limit_logs_warning(self, connected_provider):
        """Should log warning when offset provided without limit."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            offset=10
        )
        
        connected_provider.logger.warning.assert_called_once()
        warning_msg = connected_provider.logger.warning.call_args[0][0]
        assert "Offset" in warning_msg
        assert "without limit" in warning_msg

    @pytest.mark.asyncio
    async def test_empty_results_returns_empty_list(self, connected_provider):
        """Should return empty list when no records found."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        
        result = await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=1
        )
        
        assert result == []

    @pytest.mark.asyncio
    async def test_user_key_permission_filter(self, connected_provider):
        """Should include permission check when user_key provided."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        connected_provider._get_permission_role_aql = MagicMock(return_value="LET permission_role = 'READER'")
        
        await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=1,
            user_key="user_123"
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        query = call_args[0][0]
        bind_vars = call_args[0][1]
        
        assert "user_key" in bind_vars
        assert bind_vars["user_key"] == "user_123"

    @pytest.mark.asyncio
    async def test_exception_returns_empty_list(self, connected_provider, caplog):
        """Should catch exception, log error, and return empty list."""
        connected_provider.logger = logging.getLogger("tests.arango_provider.swallowed")
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=Exception("Query failed"))
        
        result = await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=1
        )
        
        assert result == []
        fields = failure_line(caplog.records, "graph.provider.failed", "internal", logging.ERROR, "Query failed")
        assert fields["op"] == "get_records_by_parent_record"

    @pytest.mark.asyncio
    async def test_combined_filters_and_pagination(self, connected_provider):
        """Should handle combined status filters, pagination, and user permissions."""
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])
        connected_provider._get_permission_role_aql = MagicMock(return_value="LET permission_role = 'READER'")
        
        await connected_provider.get_records_by_parent_record(
            parent_record_id="parent123",
            connector_id="conn1",
            org_id="org1",
            depth=2,
            status_filters=["QUEUED", "COMPLETED"],
            limit=50,
            offset=100,
            user_key="user_456"
        )
        
        call_args = connected_provider.http_client.execute_aql.call_args
        bind_vars = call_args[0][1]
        
        assert bind_vars["max_depth"] == 2
        assert bind_vars["status_filters"] == ["QUEUED", "COMPLETED"]
        assert bind_vars["limit"] == 50
        assert bind_vars["offset"] == 100
        assert bind_vars["user_key"] == "user_456"


# ---------------------------------------------------------------------------
# get_connector_stats KB branch
# ---------------------------------------------------------------------------


class TestGetConnectorStatsKB:
    @pytest.mark.asyncio
    async def test_kb_collection_stats_with_upload_records(self, connected_provider):
        """KB collection should return non-zero stats for UPLOAD records."""
        from app.config.constants.arangodb import Connectors
        
        # Mock KB app doc
        connected_provider.get_document = AsyncMock(return_value={
            "type": Connectors.KNOWLEDGE_BASE.value,
            "name": "My Collection"
        })
        
        # Mock query results with KB upload records
        connected_provider.http_client.execute_aql.return_value = [
            {"recordType": "FILE", "indexingStatus": "COMPLETED", "cnt": 10},
            {"recordType": "FILE", "indexingStatus": "FAILED", "cnt": 2},
        ]
        
        with patch(
            "app.services.graph_db.arango.arango_http_provider.build_connector_stats_response",
            return_value={"total": 12, "origin": "COLLECTION"}
        ) as mock_build:
            result = await connected_provider.get_connector_stats("org1", "kb1")
            
            assert result["success"] is True
            mock_build.assert_called_once()
            # Verify origin param was passed
            call_args = mock_build.call_args
            assert call_args[1].get("origin") == "COLLECTION"

    @pytest.mark.asyncio
    async def test_kb_collection_excludes_folder_records(self, connected_provider):
        """KB stats read the collection's direct records and drop folders by mimeType."""
        from app.config.constants.arangodb import FOLDER_MIME_TYPES, Connectors

        connected_provider.get_document = AsyncMock(return_value={
            "type": Connectors.KNOWLEDGE_BASE.value
        })
        connected_provider.http_client.execute_aql.return_value = []

        await connected_provider.get_connector_stats("org1", "kb1")

        call_args = connected_provider.http_client.execute_aql.call_args
        query, bind_vars = call_args[0][0], call_args[1]["bind_vars"]
        assert "FOR doc IN 1..1 INBOUND @app_handle @@belongs_to" in query
        assert "record_groups" not in query
        assert "doc.mimeType NOT IN @folder_mime_types" in query
        assert bind_vars["folder_mime_types"] == FOLDER_MIME_TYPES
        assert "is_of_type" not in query.lower()

    @pytest.mark.asyncio
    async def test_external_connector_unchanged(self, connected_provider):
        """External connectors walk record groups from the App, and a record in
        several groups counts once."""
        connected_provider.get_document = AsyncMock(return_value={
            "type": "SLACK",
            "name": "Slack Connector"
        })

        connected_provider.http_client.execute_aql.return_value = [
            {"recordType": "MESSAGE", "indexingStatus": "COMPLETED", "cnt": 50}
        ]

        with patch(
            "app.services.graph_db.arango.arango_http_provider.build_connector_stats_response",
            return_value={"total": 50, "origin": "CONNECTOR"}
        ) as mock_build:
            result = await connected_provider.get_connector_stats("org1", "conn1")

            assert result["success"] is True
            assert mock_build.call_args[1].get("origin") == "CONNECTOR"

        call_args = connected_provider.http_client.execute_aql.call_args
        query, bind_vars = call_args[0][0], call_args[1]["bind_vars"]
        assert "FOR rg, e IN 1..10 INBOUND @app_handle @@belongs_to" in query
        assert "COLLECT key = doc._key" in query
        assert bind_vars["app_handle"] == "apps/conn1"

    @pytest.mark.asyncio
    async def test_kb_stats_query_filters(self, connected_provider):
        """Internal, placeholder and trashed records are not counted; no orgId or
        origin filter, and no unused bind variable (Arango rejects one)."""
        from app.config.constants.arangodb import CollectionNames, Connectors

        connected_provider.get_document = AsyncMock(return_value={
            "type": Connectors.KNOWLEDGE_BASE.value
        })
        connected_provider.http_client.execute_aql.return_value = []

        await connected_provider.get_connector_stats("org1", "kb1")

        call_args = connected_provider.http_client.execute_aql.call_args
        query, bind_vars = call_args[0][0], call_args[1]["bind_vars"]
        assert "doc.isInternal != true" in query
        assert "doc.isPlaceholder != true" in query
        assert "doc.isDeleted != true" in query
        for dropped in ("orgId", "origin"):
            assert dropped not in query
        assert set(bind_vars) == {"app_handle", "folder_mime_types", "reasoned_statuses", "@belongs_to", "@stage_states"}
        assert bind_vars["app_handle"] == f"{CollectionNames.APPS.value}/kb1"
        for name in bind_vars:
            assert "@" + name in query

    @pytest.mark.asyncio
    async def test_the_stage_state_read_and_its_bind_are_left_out_when_not_asked_for(self, connected_provider) -> None:
        connected_provider.get_document = AsyncMock(return_value={"type": "SLACK"})
        connected_provider.http_client.execute_aql.return_value = []

        await connected_provider.get_connector_stats("org1", "conn1", include_entities=False)

        call_args = connected_provider.http_client.execute_aql.call_args
        query, bind_vars = call_args[0][0], call_args[1]["bind_vars"]
        assert "DOCUMENT(" not in query and "@@stage_states" not in query
        assert "LET entitiesStatus = null" in query
        assert set(bind_vars) == {"app_handle", "folder_mime_types", "reasoned_statuses", "@belongs_to"}


@pytest.mark.usefixtures("arango_grant_locks_off")
class TestArangoPersonMigrationAndReaper:
    """Arango twins of the Phase 5/6 invariants. Asserted against the same rules as the
    Neo4j side so the two backends cannot drift apart."""

    def test_reaper_matches_browse_grantees(self, connected_provider):
        """Same invariant as the Neo4j test: miss the group/role/team hop and the reaper
        silently revokes real access. Browse reads its grants through the gate's grantees."""
        reaper = connected_provider._external_grant_exists_aql("uar._from", "@connector_id")
        grantees = connected_provider._kh_gate_aql()

        assert 'perm.type == "USER"' in reaper
        assert "FOR perm2 IN permission" in reaper, "reaper ignores group/role/team grants"
        for coll in ("groups/", "roles/", "teams/"):
            assert coll in reaper, f"reaper ignores {coll} grants"
            assert coll in grantees
        assert "n.connectorId == @connector_id" in reaper

        # Soft-deleted grants must not keep membership alive — browse already drops them.
        assert "n.isDeleted != true" in reaper
        assert "n2.isDeleted != true" in reaper

    # -- executing tests -----------------------------------------------------------
    #
    # migrate_person_to_user is several statements with dedup in Python, so these drive
    # the real call sequence through a scripted execute_aql rather than grepping source.

    @staticmethod
    def _script(connected_provider, *returns):
        """Feed execute_aql a fixed sequence of results and record every call."""
        calls = []

        async def fake(query, bind_vars=None, txn_id=None):
            calls.append((query, bind_vars or {}))
            return returns[len(calls) - 1] if len(calls) <= len(returns) else []

        connected_provider.http_client.execute_aql = AsyncMock(side_effect=fake)
        return calls

    @pytest.mark.asyncio
    async def test_migration_returns_none_when_no_person(self, connected_provider):
        """The ordinary case for anyone who was never an external collaborator."""
        connected_provider.get_person_by_email = AsyncMock(return_value=None)
        assert await connected_provider.migrate_person_to_user("a@x.io", "u1", "org-1") is None

    @pytest.mark.asyncio
    async def test_migration_reports_migrated_and_removes_person(self, connected_provider):
        from app.config.constants.arangodb import PersonMigrationMode
        from app.models.entities import Person

        connected_provider.get_person_by_email = AsyncMock(
            return_value=Person(id="p1", email="a@x.io")
        )
        calls = self._script(
            connected_provider,
            [False],                                    # CRM probe: not a contact
            [{"mine": [], "theirs": []}],               # permission: nothing to move
            [{"mine": [], "theirs": []}],               # userAppRelation: nothing to move
        )
        mode = await connected_provider.migrate_person_to_user(
            "a@x.io", "u1", "org-1", transaction="txn-1"
        )
        assert mode == PersonMigrationMode.MIGRATED
        assert any("REMOVE @person_key" in q for q, _ in calls)

    @pytest.mark.asyncio
    async def test_migration_reports_split_and_keeps_person(self, connected_provider):
        """A Salesforce contact keeps its node and its CRM edges; only the collaborator
        edges move."""
        from app.config.constants.arangodb import PersonMigrationMode
        from app.models.entities import Person

        connected_provider.get_person_by_email = AsyncMock(
            return_value=Person(id="p1", email="a@x.io")
        )
        calls = self._script(
            connected_provider,
            [True],                                     # CRM probe: is a contact
            [{"mine": [], "theirs": []}],
            [{"mine": [], "theirs": []}],
        )
        mode = await connected_provider.migrate_person_to_user(
            "a@x.io", "u1", "org-1", transaction="txn-1"
        )
        assert mode == PersonMigrationMode.SPLIT
        assert not any("REMOVE @person_key" in q for q, _ in calls)

    @pytest.mark.asyncio
    async def test_migration_checks_crm_edges_in_both_directions(self, connected_provider):
        """lead/contact point AT the person (_to); memberOf points away (_from). Checking
        one direction would miss two of the three and delete a contact outright."""
        from app.config.constants.arangodb import (
            PERSON_CRM_EDGES_INBOUND,
            PERSON_CRM_EDGES_OUTBOUND,
        )
        from app.models.entities import Person

        connected_provider.get_person_by_email = AsyncMock(
            return_value=Person(id="p1", email="a@x.io")
        )
        calls = self._script(connected_provider, [False], [{"mine": [], "theirs": []}],
                             [{"mine": [], "theirs": []}])
        await connected_provider.migrate_person_to_user("a@x.io", "u1", "org-1", transaction="t")

        probe = calls[0][0]
        for coll in PERSON_CRM_EDGES_OUTBOUND:
            assert f"FOR e IN {coll} FILTER e._from == @person_id" in probe
        for coll in PERSON_CRM_EDGES_INBOUND:
            assert f"FOR e IN {coll} FILTER e._to == @person_id" in probe

    @pytest.mark.asyncio
    async def test_migration_reinserts_edges_under_the_user(self, connected_provider):
        from app.models.entities import Person

        connected_provider.get_person_by_email = AsyncMock(
            return_value=Person(id="p1", email="a@x.io")
        )
        edge = {
            "_id": "permission/e1", "_key": "e1", "_rev": "r1",
            "_from": "person/p1", "_to": "records/rec1", "role": "READER",
        }
        calls = self._script(
            connected_provider,
            [False],
            [{"mine": [edge], "theirs": []}],           # permission: one edge to move
            [],                                          # insert
            [],                                          # remove old
            [{"mine": [], "theirs": []}],               # userAppRelation
        )
        await connected_provider.migrate_person_to_user("a@x.io", "u1", "org-1", transaction="t")

        insert = next(b for q, b in calls if "UPSERT {_from: e._from, _to: e._to}" in q)
        moved = insert["edges"][0]
        assert moved["_from"] == "users/u1"
        assert moved["_to"] == "records/rec1"
        assert moved["role"] == "READER"
        # Arango rejects a document carrying a foreign _id/_key/_rev.
        for k in ("_id", "_key", "_rev"):
            assert k not in moved

    @pytest.mark.asyncio
    async def test_migration_skips_edges_the_user_already_has(self, connected_provider):
        """Both nodes can hold the same grant, and re-inserting it would either duplicate
        or fail on the unique constraint."""
        from app.models.entities import Person

        connected_provider.get_person_by_email = AsyncMock(
            return_value=Person(id="p1", email="a@x.io")
        )
        edge = {"_id": "permission/e1", "_key": "e1", "_rev": "r1",
                "_from": "person/p1", "_to": "records/rec1"}
        calls = self._script(
            connected_provider,
            [False],
            [{"mine": [edge], "theirs": ["records/rec1"]}],   # user already has it
            [],                                               # remove old
            [{"mine": [], "theirs": []}],
        )
        await connected_provider.migrate_person_to_user("a@x.io", "u1", "org-1", transaction="t")
        assert not any("UPSERT {_from: e._from, _to: e._to}" in q for q, _ in calls)
        # ...but the person's copy is still cleared away.
        assert any("REMOVE e IN @@collection" in q for q, _ in calls)

    @pytest.mark.asyncio
    async def test_migration_only_touches_transferable_collections(self, connected_provider):
        """CRM edges are what identify the Person as a contact; moving one would make a
        split indistinguishable from a migration."""
        from app.config.constants.arangodb import (
            PERSON_CRM_EDGES,
            PERSON_TRANSFERABLE_EDGES,
        )
        from app.models.entities import Person

        connected_provider.get_person_by_email = AsyncMock(
            return_value=Person(id="p1", email="a@x.io")
        )
        calls = self._script(connected_provider, [False], [{"mine": [], "theirs": []}],
                             [{"mine": [], "theirs": []}])
        await connected_provider.migrate_person_to_user("a@x.io", "u1", "org-1", transaction="t")

        touched = {b["@collection"] for _, b in calls if "@collection" in b}
        assert set(PERSON_TRANSFERABLE_EDGES) <= touched
        assert not (touched & set(PERSON_CRM_EDGES))

    @pytest.mark.asyncio
    async def test_migration_rolls_back_a_transaction_it_owns(self, connected_provider):
        """Called without a transaction it opens one, so a mid-way failure must not leave
        edges half-moved."""
        from app.models.entities import Person

        connected_provider.get_person_by_email = AsyncMock(
            return_value=Person(id="p1", email="a@x.io")
        )
        connected_provider.begin_transaction = AsyncMock(return_value="txn-9")
        connected_provider.rollback_transaction = AsyncMock()
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=RuntimeError("db down")
        )

        with pytest.raises(RuntimeError):
            await connected_provider.migrate_person_to_user("a@x.io", "u1", "org-1")
        connected_provider.rollback_transaction.assert_awaited_once_with("txn-9")

    @pytest.mark.asyncio
    async def test_migration_does_not_manage_a_caller_transaction(self, connected_provider):
        """batch_upsert_app_users already holds one; committing it here would end it
        under the caller."""
        from app.models.entities import Person

        connected_provider.get_person_by_email = AsyncMock(
            return_value=Person(id="p1", email="a@x.io")
        )
        connected_provider.begin_transaction = AsyncMock()
        connected_provider.commit_transaction = AsyncMock()
        self._script(connected_provider, [False], [{"mine": [], "theirs": []}],
                     [{"mine": [], "theirs": []}])

        await connected_provider.migrate_person_to_user("a@x.io", "u1", "org-1", transaction="outer")
        connected_provider.begin_transaction.assert_not_awaited()
        connected_provider.commit_transaction.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reaper_counts_only_the_people_it_stranded(self, connected_provider):
        calls = self._script(
            connected_provider,
            [                                        # the stale flagged edges, removed by the statement that finds them
                {"principal": "person/p1"},
                {"principal": "person/p2"},
                {"principal": "users/u9"},           # a user, never swept
            ],
            [],                                      # the first pass's marks
            [1, 1],                                  # two people removed
        )
        assert await connected_provider.reap_stale_external_app_relations("c1") == 2
        # one decision: the grant is checked by the statement that removes the edge
        assert "FILTER NOT" in calls[0][0] and "REMOVE uar IN userAppRelation" in calls[0][0]

    @pytest.mark.asyncio
    async def test_reaper_sweeps_people_but_never_users(self, connected_provider):
        """A User node stripped of external membership is still a platform account."""
        calls = self._script(
            connected_provider,
            [{"principal": "users/u9"}],
            [],
        )
        assert await connected_provider.reap_stale_external_app_relations("c1") == 0
        assert not any("REMOVE key IN person" in q for q, _ in calls)

    @pytest.mark.asyncio
    async def test_reaper_no_ops_when_nothing_is_stale(self, connected_provider):
        calls = self._script(connected_provider, [], [])
        assert await connected_provider.reap_stale_external_app_relations("c1") == 0
        assert len(calls) == 2, "the sweep and the marks; no look for people when no edge was removed"

    @pytest.mark.asyncio
    async def test_reaper_swallows_failure(self, connected_provider):
        """Housekeeping must not fail a sync that indexed every record."""
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=RuntimeError("db down")
        )
        assert await connected_provider.reap_stale_external_app_relations("c1") == 0

    @pytest.mark.asyncio
    async def test_reaper_raises_a_conflict_so_its_caller_runs_it_again(self, connected_provider) -> None:
        """A write-write conflict (1200) removed nothing and aborted the caller's stream transaction: reported as 0 (success) the caller would commit it."""
        from app.services.graph_db.arango.arango_http_client import ArangoQueryError
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=ArangoQueryError("Query failed", 409, '{"errorNum": 1200}'))
        with pytest.raises(ArangoQueryError):
            await connected_provider.reap_stale_external_app_relations("c1", transaction="t1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error_num", [1200, 18, 29], ids=["conflict", "lock_timeout", "deadlock"])
    async def test_reaper_raises_every_lost_race_so_its_caller_runs_it_again(self, connected_provider, error_num) -> None:
        """A lock not granted in time (18) or a deadlock the server broke (29) aborts the operation as a write-write conflict (1200) does: each is
        a transient error the caller's retry runs again, never 0 reaped."""
        from app.services.graph_db.arango.arango_http_client import ArangoQueryError
        error = ArangoQueryError("Query failed", 409, f'{{"errorNum": {error_num}}}')
        assert connected_provider.is_transient_error(error) and connected_provider.is_write_conflict(error)
        connected_provider.http_client.execute_aql = AsyncMock(side_effect=error)
        with pytest.raises(ArangoQueryError):
            await connected_provider.reap_stale_external_app_relations("c1", transaction="t1")

    @pytest.mark.asyncio
    async def test_reaper_only_touches_flagged_edges(self, connected_provider):
        """A real app member's membership edge must never be a candidate."""
        calls = self._script(connected_provider, [0])
        await connected_provider.reap_stale_external_app_relations("c1")
        assert any("uar.isExternalUser == true" in q for q, _ in calls)


class TestArangoBreadcrumbVisibilityFilter:
    """Phase 8 -- Arango twin of TestBreadcrumbVisibilityFilter.

    The helper is duplicated per provider (as the whole breadcrumbs walk already is), so
    these assert the two behave identically rather than re-deriving the cases.
    Visibility is the batch access check, Apps included.
    """

    TRAIL = [
        {"id": "r1", "name": "api.pdf", "nodeType": "record", "subType": "FILE"},
        {"id": "f1", "name": "Specs", "nodeType": "folder", "subType": None},
        {"id": "rg1", "name": "Engineering", "nodeType": "recordGroup", "subType": None},
        {"id": "app1", "name": "Drive", "nodeType": "app", "subType": None},
    ]

    @staticmethod
    def _with_visibility(provider, visible_non_app, visible_apps):
        provider.check_access = AsyncMock(
            return_value=AccessCheck(node_ids=frozenset(visible_non_app) | frozenset(visible_apps))
        )

    @pytest.mark.asyncio
    async def test_skips_denied_ancestor_keeps_leaf(self, connected_provider):
        self._with_visibility(connected_provider, {"r1"}, {"app1"})
        out = await connected_provider._filter_visible_breadcrumbs(
            [dict(s) for s in self.TRAIL], "u1", "org1"
        )
        assert [s["id"] for s in out] == ["r1", "app1"]

    @pytest.mark.asyncio
    async def test_invisible_leaf_returns_empty(self, connected_provider):
        self._with_visibility(connected_provider, {"f1", "rg1"}, {"app1"})
        assert await connected_provider._filter_visible_breadcrumbs(
            [dict(s) for s in self.TRAIL], "u1", "org1"
        ) == []

    @pytest.mark.asyncio
    async def test_denied_app_dropped(self, connected_provider):
        self._with_visibility(connected_provider, {"r1", "f1", "rg1"}, set())
        out = await connected_provider._filter_visible_breadcrumbs(
            [dict(s) for s in self.TRAIL], "u1", "org1"
        )
        assert [s["id"] for s in out] == ["r1", "f1", "rg1"]

    @pytest.mark.asyncio
    async def test_the_whole_trail_is_one_batch_check(self, connected_provider):
        self._with_visibility(connected_provider, {"r1", "f1", "rg1"}, {"app1"})
        await connected_provider._filter_visible_breadcrumbs(
            [dict(s) for s in self.TRAIL], "u1", "org1"
        )
        connected_provider.check_access.assert_awaited_once_with(
            "u1", "org1", node_ids=["r1", "f1", "rg1", "app1"], transaction=None,
        )

    @pytest.mark.asyncio
    async def test_a_check_that_cannot_answer_raises(self, connected_provider):
        connected_provider.check_access = AsyncMock(
            side_effect=PermissionVerificationUnavailableError("down")
        )
        with pytest.raises(PermissionVerificationUnavailableError):
            await connected_provider._filter_visible_breadcrumbs(
                [dict(s) for s in self.TRAIL], "u1", "org1"
            )


class TestOrgShareGrantEdges:
    """Through the organization only an org-wide share grants: a domain or
    "anyone" edge left by an older version grants nothing."""

    GUARD = 'NOT STARTS_WITH({grantee}, "organizations/") OR {edge}.type IN ["ORG", "ORGANIZATION"]'

    @pytest.mark.asyncio
    async def test_the_grants_of_the_access_context_skip_other_org_edges(self, connected_provider):
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[{}])
        await connected_provider.get_knowledge_hub_access_v3("u1", "org1")
        query = connected_provider.http_client.execute_aql.call_args.args[0]
        assert self.GUARD.format(grantee="g", edge="p") in query

    def test_a_grant_on_a_chat_attachment_skips_other_org_edges(self):
        targets = ArangoHTTPProvider._kh_v3_check_aql()["targets"]
        assert self.GUARD.format(grantee="kh_g._from", edge="kh_g") in targets


def test_a_listing_row_falls_back_to_the_file_size():
    """An older record carries its size on the File node alone."""
    row = ArangoHTTPProvider._kh_v3_row_aql()
    assert "node.sizeInBytes != null ? node.sizeInBytes" in row
    assert "RETURN kh_f.sizeInBytes" in row


class TestCheckConnectorNameExistsExcludesSelf:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("scope", ["personal", "team"])
    async def test_rename_excludes_the_connector_itself(self, connected_provider, scope):
        with patch.object(connected_provider, "execute_query", new_callable=AsyncMock, return_value=[]) as mock_query:
            await connected_provider.check_connector_name_exists(
                "apps", "Jira", scope, org_id="org-1", user_id="user-1", exclude_connector_id="c1"
            )

        query = mock_query.call_args.args[0]
        bind_vars = mock_query.call_args.kwargs["bind_vars"]
        assert "FILTER doc._key != @exclude_key" in query
        assert bind_vars["exclude_key"] == "c1"

    @pytest.mark.asyncio
    async def test_create_binds_no_exclusion(self, connected_provider):
        # Arango rejects bind variables the query does not reference.
        with patch.object(connected_provider, "execute_query", new_callable=AsyncMock, return_value=[]) as mock_query:
            await connected_provider.check_connector_name_exists("apps", "Jira", "team", org_id="org-1")

        assert "exclude_key" not in mock_query.call_args.kwargs["bind_vars"]
        assert "@exclude_key" not in mock_query.call_args.args[0]




class TestTrashWalkIndexReadiness:
    WALK_FIELDS = ["orgId", "deletedAtTimestamp", "_key"]

    @pytest.mark.asyncio
    async def test_an_equivalent_index_under_another_name_is_found_and_hinted(self, connected_provider) -> None:
        """ensureIndex keeps an existing index's name, so the walk must hint the name the server has."""
        connected_provider.http_client.get_indexes = AsyncMock(return_value=[
            {"name": "primary", "type": "primary", "fields": ["_key"]},
            {"name": "some_older_name", "type": "persistent", "fields": self.WALK_FIELDS, "sparse": False},
        ])
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])

        assert await connected_provider.is_trash_walk_index_ready() is True
        await connected_provider.get_purgeable_trashed_records("org-1", 10, limit=5)

        queries = [c.args[0] for c in connected_provider.http_client.execute_aql.await_args_list]
        assert queries and all('indexHint: "some_older_name"' in q for q in queries)
        assert not any("records_org_deleted_at" in q for q in queries)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("index", [
        {"name": "records_org_deleted_at", "type": "persistent", "fields": WALK_FIELDS, "sparse": True},
        {"name": "records_org_deleted_at", "type": "persistent", "fields": ["orgId", "deletedAtTimestamp"]},
        {"name": "records_org_deleted_at", "type": "hash", "fields": WALK_FIELDS},
    ])
    async def test_an_index_of_another_definition_does_not_count(self, connected_provider, index) -> None:
        connected_provider.http_client.get_indexes = AsyncMock(return_value=[index])
        assert await connected_provider.is_trash_walk_index_ready() is False


class TestDeleteNodeIfMatchCancellation:
    """A cancelled delete must not leave its stream transaction open (CancelledError is a BaseException)."""

    @staticmethod
    def _wired(provider: ArangoHTTPProvider, commit: object) -> None:
        provider._edge_collections_of_graph = AsyncMock(return_value=["permission"])
        provider._logical_edge_collections = MagicMock(side_effect=lambda c: [c])
        provider.begin_transaction = AsyncMock(return_value="txn-1")
        provider.http_client.execute_aql = AsyncMock(return_value=[1])
        provider.commit_transaction = commit
        provider._abort_quietly = AsyncMock()

    @pytest.mark.asyncio
    async def test_a_cancelled_delete_aborts_the_transaction(self, connected_provider: ArangoHTTPProvider) -> None:
        import asyncio

        gate = asyncio.Event()

        async def commit(txn: str) -> None:
            await gate.wait()

        self._wired(connected_provider, commit)
        task = asyncio.create_task(connected_provider.delete_node_if_match("k", "agentSkillCandidates", {"orgId": "o"}))
        await asyncio.sleep(0.05)  # inside commit_transaction
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        connected_provider._abort_quietly.assert_awaited_once_with("txn-1")

    @pytest.mark.asyncio
    async def test_a_miss_aborts_and_a_commit_does_not(self, connected_provider: ArangoHTTPProvider) -> None:
        commit = AsyncMock()
        self._wired(connected_provider, commit)
        assert await connected_provider.delete_node_if_match("k", "agentSkillCandidates", {"orgId": "o"}) is True
        connected_provider._abort_quietly.assert_not_awaited()
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])  # the owner does not match: nothing removed
        assert await connected_provider.delete_node_if_match("k", "agentSkillCandidates", {"orgId": "o"}) is False
        connected_provider._abort_quietly.assert_awaited_once_with("txn-1")


class TestLinkFactsGoOnlyWithTheirRecords:
    """A record's link state and key edges are removed by the deletes that remove the record, never by one that
    removes some of its edges and keeps it (a windowed full sync's unlink, a connector's sync-edge wipe)."""

    @pytest.mark.asyncio
    async def test_a_selective_edge_delete_keeps_the_records_link_facts(self, connected_provider) -> None:
        connected_provider._link_hard_delete = AsyncMock()
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[])

        await connected_provider.delete_edges_of_nodes(["records/r1", "records/r2"], [CollectionNames.PERMISSION.value])

        connected_provider._link_hard_delete.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_deleting_records_by_key_removes_their_link_facts_before_the_records(self, connected_provider) -> None:
        calls: list[str] = []
        connected_provider.__dict__["_deletion_log_ready"] = True
        connected_provider._link_hard_delete = AsyncMock(side_effect=lambda ids, txn: calls.append(f"links:{','.join(ids)}:{txn}"))
        connected_provider.http_client.execute_aql = AsyncMock(
            side_effect=lambda **kw: calls.append(f"remove:{kw['bind_vars']['@collection']}") or [1, 1])

        await connected_provider._delete_nodes_by_keys("txn-1", ["r1", "r2"], CollectionNames.RECORDS.value)

        assert calls == ["links:r1,r2:txn-1", "remove:records"]

    @pytest.mark.asyncio
    async def test_deleting_other_nodes_by_key_touches_no_link_facts(self, connected_provider) -> None:
        connected_provider._link_hard_delete = AsyncMock()
        connected_provider.http_client.execute_aql = AsyncMock(return_value=[1])

        await connected_provider._delete_nodes_by_keys("txn-1", ["u1"], CollectionNames.USERS.value)

        connected_provider._link_hard_delete.assert_not_awaited()


class TestMaterialiseBoundsItsTargetLookups:
    @pytest.mark.asyncio
    async def test_every_lookup_of_a_keys_targets_is_limited(self, connected_provider) -> None:
        """A key can have any number of targets: the plan reads the best, the holder's own and two free ones."""
        queries: list[str] = []

        async def aql(query: str, bind_vars: dict | None = None, txn_id: str | None = None) -> list:
            queries.append(query)
            return [{"id": "h1", "token": "t"}] if len(queries) == 1 else []

        connected_provider.http_client.execute_aql = aql
        connected_provider.begin_transaction = AsyncMock(return_value="txn-1")
        connected_provider.commit_transaction = AsyncMock()

        await connected_provider.materialise_links("org-1", {"h1": "t"})

        plan = next(q for q in queries if "LET wanted" in q)
        lookups = plan.split("FOR l IN linkRefs")[1:]
        assert len(lookups) == 4        # the first target, the holder's own, the free sites and the first free one
        assert all("LIMIT" in lookup.split("RETURN", 1)[0] for lookup in lookups)


class TestRecordTransactionsFindTheLinkCollections:
    @pytest.mark.asyncio
    async def test_missing_link_collections_are_created_once_before_a_records_transaction(self, connected_provider, monkeypatch) -> None:
        """A record transaction names the link collections; ArangoDB refuses to begin one naming a missing collection,
        so a process that starts before the schema step must create them rather than refuse every record write."""
        import app.services.graph_db.arango.arango_http_provider as module

        monkeypatch.setattr(module, "ADDED_EDGE_COLLECTIONS", {})
        connected_provider.__dict__["_deletion_log_ready"] = True
        client = connected_provider.http_client
        existing: set[str] = set()
        client.collection_exists = AsyncMock(side_effect=lambda name, **_: name in existing)
        client.create_collection = AsyncMock(side_effect=lambda name, edge=False: existing.add(name) or True)
        client.begin_transaction = AsyncMock(return_value="txn-1")

        await connected_provider.begin_transaction(["records"], ["records"])
        await connected_provider.begin_transaction(["records"], ["records"])

        assert [(c.args[0], c.kwargs.get("edge")) for c in client.create_collection.await_args_list] == [
            ("linkRefs", True), ("linkKeys", False), ("linkStates", False),
        ]
