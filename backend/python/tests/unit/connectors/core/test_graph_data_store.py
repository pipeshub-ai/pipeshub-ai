"""Tests for GraphDataStore and GraphTransactionStore."""

import asyncio
import contextlib
import logging
import random
from collections.abc import AsyncIterator, Callable
from typing import Never
from unittest.mock import AsyncMock, MagicMock, call, create_autospec, patch

import pytest

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.data_store import (
    graph_data_store as graph_data_store_module,
)
from app.connectors.core.base.data_store.graph_data_store import (
    GraphDataStore,
    GraphTransactionStore,
    _is_deadlock_error,
    retry_on_deadlock,
    will_retry,
)
from app.models.entities import Person
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.services.graph_db.errors import UniqueConstraintViolation
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from tests.support.log_capture import assert_not_logged_mock


def create_deadlock_error() -> Exception:
    """Create a mock Neo4j TransientError with DeadlockDetected."""
    class TransientError(Exception):
        pass

    return TransientError(
        "{neo4j_code: Neo.TransientError.Transaction.DeadlockDetected} "
        "{message: ForsetiClient[transactionId=558, clientId=1] can't acquire ExclusiveLock "
        "because holders of that lock are waiting for ForsetiClient[transactionId=558, clientId=1]}"
    )


@pytest.fixture
def mock_graph_provider():
    """Create a mock IGraphDBProvider."""
    provider = MagicMock()
    provider.logger = logging.getLogger("test_graph")
    # Make all methods async
    provider.begin_transaction = AsyncMock(return_value="txn-123")
    provider.commit_transaction = AsyncMock()
    provider.lock_external_app_memberships = AsyncMock()
    provider.rollback_transaction = AsyncMock()
    provider.get_document = AsyncMock(return_value=None)
    provider.get_record_by_external_id = AsyncMock(return_value=None)
    provider.get_record_by_external_revision_id = AsyncMock(return_value=None)
    provider.get_record_by_issue_key = AsyncMock(return_value=None)
    provider.get_records_by_status = AsyncMock(return_value=[])
    provider.get_record_group_by_external_id = AsyncMock(return_value=None)
    provider.get_record_by_path = AsyncMock(return_value=None)
    provider.get_file_record_by_id = AsyncMock(return_value=None)
    provider.get_record_group_by_id = AsyncMock(return_value=None)
    provider.create_record_groups_relation = AsyncMock()
    provider.get_user_by_email = AsyncMock(return_value=None)
    provider.get_user_by_source_id = AsyncMock(return_value=None)
    provider.get_app_user_by_email = AsyncMock(return_value=None)
    provider.get_record_owner_source_user_email = AsyncMock(return_value=None)
    provider.get_user_by_user_id = AsyncMock(return_value=None)
    provider.delete_nodes = AsyncMock()
    provider.delete_blocks_for_records = AsyncMock(return_value=0)
    provider.delete_record_by_external_id = AsyncMock()
    provider.remove_user_access_to_record = AsyncMock()
    provider.delete_edge = AsyncMock()
    provider.delete_edges_from = AsyncMock()
    provider.delete_edges_to = AsyncMock()
    provider.delete_parent_child_edge_to_record = AsyncMock(return_value=1)
    provider.delete_edges_to_groups = AsyncMock()
    provider.delete_edges_between_collections = AsyncMock()
    provider.delete_edges_by_relationship_types = AsyncMock(return_value=2)
    provider.delete_nodes_and_edges = AsyncMock()
    provider.get_user_group_by_external_id = AsyncMock(return_value=None)
    provider.get_app_role_by_external_id = AsyncMock(return_value=None)
    provider.get_users = AsyncMock(return_value=[])
    provider.get_app_users = AsyncMock(return_value=[])
    provider.get_user_groups = AsyncMock(return_value=[])
    provider.batch_upsert_people = AsyncMock()
    provider.batch_upsert_records = AsyncMock()
    provider.batch_upsert_record_groups = AsyncMock()
    provider.batch_upsert_record_permissions = AsyncMock()
    provider.batch_create_user_app_edges = AsyncMock(return_value=5)
    provider.batch_upsert_user_groups = AsyncMock()
    provider.batch_upsert_app_roles = AsyncMock()
    provider.batch_upsert_app_users = AsyncMock()
    provider.batch_upsert_orgs = AsyncMock()
    provider.batch_upsert_nodes = AsyncMock()
    provider.batch_create_edges = AsyncMock()
    provider.batch_delete_edges = AsyncMock(return_value=0)
    provider.batch_upsert_node_relations = AsyncMock()
    provider.batch_create_entity_relations = AsyncMock()
    provider.create_record_relation = AsyncMock()
    provider.create_record_group_relation = AsyncMock()
    provider.create_inherit_permissions_relation_record_group = AsyncMock()
    provider.delete_inherit_permissions_relation_record_group = AsyncMock()
    provider.get_sync_point = AsyncMock(return_value=None)
    provider.upsert_sync_point = AsyncMock()
    provider.remove_sync_point = AsyncMock()
    provider.get_all_orgs = AsyncMock(return_value=[])
    provider.get_record_by_conversation_index = AsyncMock(return_value=None)
    provider.get_record_by_weburl = AsyncMock(return_value=None)
    provider.get_records_by_parent = AsyncMock(return_value=[])
    provider.get_records_by_record_type = AsyncMock(return_value=[])
    provider.get_record_path = AsyncMock(return_value=None)
    provider.get_app_creator_user = AsyncMock(return_value=None)
    provider.get_first_user_with_permission_to_node = AsyncMock(return_value=None)
    provider.get_users_with_permission_to_node = AsyncMock(return_value=[])
    provider.get_edges_to_node = AsyncMock(return_value=[])
    provider.get_edges_from_node = AsyncMock(return_value=[])
    provider.get_edges_from_node_with_target_name = AsyncMock(return_value=[])
    provider.get_related_node_field = AsyncMock(return_value=[])
    provider.delete_records_and_relations = AsyncMock()
    provider.get_nodes_by_field_in = AsyncMock(return_value=[])
    provider.remove_nodes_by_field = AsyncMock(return_value=0)
    provider.get_nodes_by_filters = AsyncMock(return_value=[])
    provider.delete_records_recursive = AsyncMock(return_value={"success": True})
    provider.delete_single_record = AsyncMock(return_value={"success": True})
    return provider


class TestGraphTransactionStore:
    """Tests for GraphTransactionStore delegating to graph_provider."""

    @pytest.fixture
    def tx_store(self, mock_graph_provider):
        return GraphTransactionStore(mock_graph_provider, "txn-123")

    @pytest.mark.asyncio
    async def test_repeated_group_lookup_hits_the_database_once(
        self, tx_store, mock_graph_provider
    ) -> None:
        """One batch is 100 records from one connector sharing one group."""
        mock_graph_provider.get_record_group_by_external_id = AsyncMock(
            return_value=MagicMock()
        )

        for _ in range(5):
            await tx_store.get_record_group_by_external_id("conn-1", "bucket-1")

        assert mock_graph_provider.get_record_group_by_external_id.await_count == 1

    @pytest.mark.asyncio
    async def test_a_miss_is_not_cached(self, tx_store, mock_graph_provider) -> None:
        """The group is created moments later; caching the miss would hide it."""
        mock_graph_provider.get_record_group_by_external_id = AsyncMock(return_value=None)

        await tx_store.get_record_group_by_external_id("conn-1", "bucket-1")
        await tx_store.get_record_group_by_external_id("conn-1", "bucket-1")

        assert mock_graph_provider.get_record_group_by_external_id.await_count == 2

    @pytest.mark.asyncio
    async def test_link_record_to_group_answers_the_inherit_edges_removed(
        self, tx_store, mock_graph_provider
    ) -> None:
        mock_graph_provider.link_record_to_group = AsyncMock(return_value=1)

        assert await tx_store.link_record_to_group("r1", "g1", inherit=False) == 1

        mock_graph_provider.link_record_to_group.assert_awaited_once_with(
            "r1", "g1", inherit=False, leaving_group_id=None, browse_root=None, transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_link_record_to_group_passes_the_browse_root_through(
        self, tx_store, mock_graph_provider
    ) -> None:
        mock_graph_provider.link_record_to_group = AsyncMock(return_value=0)

        await tx_store.link_record_to_group("r1", "g1", inherit=True, leaving_group_id="g0", browse_root=True)

        mock_graph_provider.link_record_to_group.assert_awaited_once_with(
            "r1", "g1", inherit=True, leaving_group_id="g0", browse_root=True, transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_deleting_a_record_drops_it_from_the_cache(
        self, tx_store, mock_graph_provider
    ) -> None:
        """A stale positive would report something that is gone."""
        mock_graph_provider.get_record_by_external_id = AsyncMock(return_value=MagicMock())
        mock_graph_provider.delete_record_by_external_id = AsyncMock()

        await tx_store.get_record_by_external_id("conn-1", "ext-1")
        await tx_store.get_record_by_external_id("conn-1", "ext-1")
        assert mock_graph_provider.get_record_by_external_id.await_count == 1

        await tx_store.delete_record_by_external_id("conn-1", "ext-1", "user-1")
        await tx_store.get_record_by_external_id("conn-1", "ext-1")

        assert mock_graph_provider.get_record_by_external_id.await_count == 2

    @pytest.mark.asyncio
    async def test_a_moved_record_stops_answering_for_its_old_path(
        self, tx_store, mock_graph_provider
    ) -> None:
        """A move re-upserts the vertex under a new path. The old path must go
        back to the database, which no longer finds it there."""
        vertex = MagicMock(id="rec-x", connector_id="conn-1", external_record_id="log.1")
        mock_graph_provider.get_record_by_external_id = AsyncMock(return_value=vertex)
        mock_graph_provider.batch_upsert_records = AsyncMock()
        await tx_store.get_record_by_external_id("conn-1", "log.1")

        moved = MagicMock(id="rec-x", connector_id="conn-1", external_record_id="log.2")
        await tx_store.batch_upsert_records([moved])
        mock_graph_provider.get_record_by_external_id = AsyncMock(return_value=None)

        assert await tx_store.get_record_by_external_id("conn-1", "log.1") is None

    @pytest.mark.asyncio
    async def test_an_upserted_record_is_reread_not_served_from_the_callers_object(
        self, tx_store, mock_graph_provider
    ) -> None:
        """The upsert merges into the stored vertex and never writes
        virtualRecordId, so the caller's object is not what the store holds.

        Serving it made a move onto an occupied path retire the occupant without
        its VRID -- no deleteRecord event, so its vectors were orphaned.
        """
        mock_graph_provider.batch_upsert_records = AsyncMock()
        written = MagicMock(id="rec-x", connector_id="conn-1", external_record_id="z",
                            virtual_record_id=None)
        await tx_store.batch_upsert_records([written])

        stored = MagicMock(id="rec-x", connector_id="conn-1", external_record_id="z",
                           virtual_record_id="vr-x")
        mock_graph_provider.get_record_by_external_id = AsyncMock(return_value=stored)

        assert await tx_store.get_record_by_external_id("conn-1", "z") is stored
        assert await tx_store.get_record_by_external_id("conn-1", "z") is stored
        assert mock_graph_provider.get_record_by_external_id.await_count == 1

    @pytest.mark.asyncio
    async def test_a_record_moved_under_a_parent_is_reread_too(self, tx_store, mock_graph_provider) -> None:
        mock_graph_provider.upsert_record_under_parent = AsyncMock()
        before = MagicMock(id="rec-x", connector_id="conn-1", external_record_id="z")
        mock_graph_provider.get_record_by_external_id = AsyncMock(return_value=before)
        await tx_store.get_record_by_external_id("conn-1", "z")

        moved = MagicMock(id="rec-x", connector_id="conn-1", external_record_id="z")
        await tx_store.upsert_record_under_parent(moved, "folder-1")

        mock_graph_provider.upsert_record_under_parent.assert_awaited_once_with(
            moved, "folder-1", transaction="txn-123"
        )
        after = MagicMock(id="rec-x")
        mock_graph_provider.get_record_by_external_id = AsyncMock(return_value=after)
        assert await tx_store.get_record_by_external_id("conn-1", "z") is after

    @pytest.mark.asyncio
    async def test_deleting_by_key_drops_it_from_the_cache(
        self, tx_store, mock_graph_provider
    ) -> None:
        """Delete by key names no path, so the cache is cleared by vertex id."""
        vertex = MagicMock(id="rec-dup")
        mock_graph_provider.get_record_by_external_id = AsyncMock(return_value=vertex)
        mock_graph_provider.delete_nodes = AsyncMock()
        await tx_store.get_record_by_external_id("conn-1", "ext-1")

        await tx_store.delete_record_by_key("rec-dup")
        await tx_store.get_record_by_external_id("conn-1", "ext-1")

        assert mock_graph_provider.get_record_by_external_id.await_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("delete", ["delete_nodes", "delete_single_record"])
    async def test_every_record_delete_drops_it_from_the_cache(
        self, tx_store, mock_graph_provider, delete
    ) -> None:
        vertex = MagicMock(id="rec-1")
        mock_graph_provider.get_record_by_external_id = AsyncMock(return_value=vertex)
        mock_graph_provider.delete_nodes = AsyncMock()
        mock_graph_provider.delete_single_record = AsyncMock(return_value={})
        await tx_store.get_record_by_external_id("conn-1", "ext-1")

        if delete == "delete_nodes":
            await tx_store.delete_nodes(["rec-1"], "records")
        else:
            await tx_store.delete_single_record("rec-1")
        await tx_store.get_record_by_external_id("conn-1", "ext-1")

        assert mock_graph_provider.get_record_by_external_id.await_count == 2

    @pytest.mark.asyncio
    async def test_each_visibility_is_cached_on_its_own(self, tx_store, mock_graph_provider) -> None:
        """A trashed record answers ALL but not LIVE; one answer must not stand in for the other."""
        trashed = MagicMock(id="rec-1")

        async def lookup(connector_id, external_id, transaction=None, visibility=RecordVisibility.ALL):
            return None if visibility is RecordVisibility.LIVE else trashed

        mock_graph_provider.get_record_by_external_id = AsyncMock(side_effect=lookup)
        assert await tx_store.get_record_by_external_id("conn-1", "ext-1") is trashed
        assert await tx_store.get_record_by_external_id(
            "conn-1", "ext-1", visibility=RecordVisibility.LIVE
        ) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("delete", ["soft_delete_records", "delete_record_by_external_id"])
    async def test_trashing_drops_the_cached_record(self, tx_store, mock_graph_provider, delete) -> None:
        mock_graph_provider.get_record_by_external_id = AsyncMock(return_value=MagicMock(id="rec-1"))
        mock_graph_provider.soft_delete_records = AsyncMock(return_value={})
        mock_graph_provider.delete_record_by_external_id = AsyncMock(return_value={})
        await tx_store.get_record_by_external_id("conn-1", "ext-1", visibility=RecordVisibility.LIVE)

        if delete == "soft_delete_records":
            await tx_store.soft_delete_records(["rec-1"], "conn-1", delete_source="sync", batch_id="b1")
        else:
            await tx_store.delete_record_by_external_id("conn-1", "ext-1", soft_delete=True)
        await tx_store.get_record_by_external_id("conn-1", "ext-1", visibility=RecordVisibility.LIVE)

        assert mock_graph_provider.get_record_by_external_id.await_count == 2

    @pytest.mark.asyncio
    async def test_deleting_other_nodes_keeps_cached_records(
        self, tx_store, mock_graph_provider
    ) -> None:
        mock_graph_provider.get_record_by_external_id = AsyncMock(return_value=MagicMock(id="rec-1"))
        mock_graph_provider.delete_nodes = AsyncMock()
        await tx_store.get_record_by_external_id("conn-1", "ext-1")

        await tx_store.delete_nodes(["rec-1"], "recordGroups")
        await tx_store.get_record_by_external_id("conn-1", "ext-1")

        assert mock_graph_provider.get_record_by_external_id.await_count == 1

    @pytest.mark.asyncio
    async def test_a_subtree_delete_drops_every_cached_record(
        self, tx_store, mock_graph_provider
    ) -> None:
        """The victims of a recursive delete are not known here by id."""
        mock_graph_provider.get_record_by_external_id = AsyncMock(return_value=MagicMock(id="child"))
        mock_graph_provider.get_record_group_by_external_id = AsyncMock(return_value=MagicMock())
        mock_graph_provider.delete_records_recursive = AsyncMock(return_value={})
        await tx_store.get_record_by_external_id("conn-1", "child-ext")
        await tx_store.get_record_group_by_external_id("conn-1", "group-ext")

        await tx_store.delete_records_recursive(["parent"], "conn-1")
        await tx_store.get_record_by_external_id("conn-1", "child-ext")
        await tx_store.get_record_group_by_external_id("conn-1", "group-ext")

        assert mock_graph_provider.get_record_by_external_id.await_count == 2
        # Groups are not records and are not part of the subtree.
        assert mock_graph_provider.get_record_group_by_external_id.await_count == 1

    @pytest.mark.asyncio
    async def test_commit(self, tx_store, mock_graph_provider) -> None:
        await tx_store.commit()
        mock_graph_provider.commit_transaction.assert_awaited_once_with("txn-123")

    @pytest.mark.asyncio
    async def test_rollback(self, tx_store, mock_graph_provider) -> None:
        await tx_store.rollback()
        mock_graph_provider.rollback_transaction.assert_awaited_once_with("txn-123")

    @pytest.mark.asyncio
    async def test_get_record_by_key(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_record_by_key("key1")
        mock_graph_provider.get_document.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_record_by_external_id(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_record_by_external_id("conn1", "ext1")
        mock_graph_provider.get_record_by_external_id.assert_awaited_once_with(
            "conn1", "ext1", transaction="txn-123", visibility=RecordVisibility.ALL
        )

    @pytest.mark.asyncio
    async def test_get_record_by_external_id_propagates_a_failed_lookup(self, tx_store, mock_graph_provider) -> None:
        """The connectors read None as "create this record", so it cannot also mean "we could not ask"."""
        from app.exceptions.graph_db_exceptions import GraphQueryError

        mock_graph_provider.get_record_by_external_id = AsyncMock(
            side_effect=GraphQueryError("db down")
        )
        with pytest.raises(GraphQueryError):
            await tx_store.get_record_by_external_id("conn1", "ext1")

    @pytest.mark.asyncio
    async def test_get_record_by_external_revision_id(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_record_by_external_revision_id("conn1", "rev1")
        mock_graph_provider.get_record_by_external_revision_id.assert_awaited_once_with("conn1", "rev1", transaction="txn-123")

    @pytest.mark.asyncio
    async def test_get_records_by_status(self, tx_store, mock_graph_provider) -> None:
        result = await tx_store.get_records_by_status("org1", "conn1", ["active"], limit=10)
        assert result == []
        mock_graph_provider.get_records_by_status.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_records_by_status_propagates_a_failed_listing(self, tx_store, mock_graph_provider) -> None:
        """An empty list means no match; a failure must stay a failure."""
        from app.exceptions.graph_db_exceptions import GraphQueryError

        mock_graph_provider.get_records_by_status = AsyncMock(
            side_effect=GraphQueryError("db down")
        )
        with pytest.raises(GraphQueryError):
            await tx_store.get_records_by_status("org1", "conn1", ["active"])

    @pytest.mark.asyncio
    async def test_batch_upsert_records(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_records([])
        mock_graph_provider.batch_upsert_records.assert_awaited_once_with(
            [], transaction="txn-123", release_trashed_external_ids=False
        )

    @pytest.mark.asyncio
    async def test_batch_upsert_records_releasing_trashed_external_ids(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_records([], release_trashed_external_ids=True)
        mock_graph_provider.batch_upsert_records.assert_awaited_once_with(
            [], transaction="txn-123", release_trashed_external_ids=True
        )

    @pytest.mark.asyncio
    async def test_batch_upsert_record_groups(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_record_groups([])
        mock_graph_provider.batch_upsert_record_groups.assert_awaited_once_with([], transaction="txn-123")

    @pytest.mark.asyncio
    async def test_batch_upsert_record_permissions(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_record_permissions("rec1", [])
        mock_graph_provider.batch_upsert_record_permissions.assert_awaited_once_with("rec1", [], transaction="txn-123")

    @pytest.mark.asyncio
    async def test_create_edges_if_absent(self, tx_store: GraphTransactionStore, mock_graph_provider: MagicMock) -> None:
        mock_graph_provider.create_edges_if_absent = AsyncMock()
        edge = {"from_id": "u1", "from_collection": "users", "to_id": "a1", "to_collection": "apps"}
        await tx_store.create_edges_if_absent([edge], "permission")
        mock_graph_provider.create_edges_if_absent.assert_awaited_once_with([edge], "permission", transaction="txn-123")

    @pytest.mark.asyncio
    async def test_delete_record_by_key(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_record_by_key("key1")
        mock_graph_provider.delete_nodes_and_edges.assert_awaited_once_with(
            ["key1"], "records", graph_name="knowledgeGraph", transaction="txn-123"
        )
        mock_graph_provider.delete_nodes.assert_not_called()
        # The record's code blocks are only reachable by recordId, so they have to
        # go with it rather than survive as an orphaned symbol projection.
        mock_graph_provider.delete_blocks_for_records.assert_awaited_once_with(
            ["key1"], transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_delete_edge(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_edge("from1", "from_coll", "to1", "to_coll", "edge_coll")
        mock_graph_provider.delete_edge.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_parent_child_edge_to_record(self, tx_store, mock_graph_provider) -> None:
        result = await tx_store.delete_parent_child_edge_to_record("rec1")
        assert result == 1
        mock_graph_provider.delete_parent_child_edge_to_record.assert_awaited_once_with("rec1", transaction="txn-123")

    @pytest.mark.asyncio
    async def test_delete_edges_by_relationship_types(self, tx_store, mock_graph_provider) -> None:
        result = await tx_store.delete_edges_by_relationship_types("from1", "from_coll", "edge_coll", ["TYPE_A"])
        assert result == 2

    @pytest.mark.asyncio
    async def test_get_user_by_email(self, tx_store, mock_graph_provider) -> None:
        result = await tx_store.get_user_by_email("test@example.com", org_id="org-1")
        assert result is None
        mock_graph_provider.get_user_by_email.assert_awaited_once_with(
            "test@example.com", transaction="txn-123", raise_on_error=False, org_id="org-1"
        )
        await tx_store.get_user_by_email("other@example.com", raise_on_error=True, org_id="org-1")
        assert mock_graph_provider.get_user_by_email.await_args == call(
            "other@example.com", transaction="txn-123", raise_on_error=True, org_id="org-1"
        )
        with pytest.raises(TypeError):      # no unscoped read: an address is unique only within an org
            await tx_store.get_user_by_email("test@example.com")  # type: ignore[call-arg]

    @pytest.mark.asyncio
    async def test_get_users_by_emails_asks_once_and_remembers_the_members(self, tx_store, mock_graph_provider) -> None:
        ann = MagicMock(id="u1")
        mock_graph_provider.get_users_by_emails = AsyncMock(return_value={"ann@x.io": ann})
        assert await tx_store.get_users_by_emails(["Ann@x.io", "bob@x.io"], org_id="org-1") == {"ann@x.io": ann}
        assert await tx_store.get_users_by_emails(["ann@x.io", "bob@x.io", "cat@x.io"], org_id="org-1") == {"ann@x.io": ann}
        assert mock_graph_provider.get_users_by_emails.await_args_list == [
            call(["ann@x.io", "bob@x.io"], transaction="txn-123", raise_on_error=False, org_id="org-1"),
            call(["bob@x.io", "cat@x.io"], transaction="txn-123", raise_on_error=False, org_id="org-1"),
        ]

    @pytest.mark.asyncio
    async def test_get_user_by_email_in_an_org_is_scoped_and_memoised_per_org(
        self, tx_store, mock_graph_provider
    ) -> None:
        mock_graph_provider.get_user_by_email = AsyncMock(return_value=MagicMock(id="u1"))
        await tx_store.get_user_by_email("test@example.com", org_id="org-1")
        await tx_store.get_user_by_email("test@example.com", org_id="org-1")
        await tx_store.get_user_by_email("test@example.com", org_id="org-2")

        assert mock_graph_provider.get_user_by_email.await_args_list == [
            call("test@example.com", transaction="txn-123", raise_on_error=False, org_id="org-1"),
            call("test@example.com", transaction="txn-123", raise_on_error=False, org_id="org-2"),
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("method", "args"),
        [
            ("get_person_by_email", ("test@example.com", "org-1")),
            ("upsert_person_by_email", (Person(email="test@example.com", org_id="org-1"),)),
        ],
    )
    async def test_principal_lookups_pass_raise_on_error_through(
        self, tx_store, mock_graph_provider, method: str, args: tuple
    ) -> None:
        setattr(mock_graph_provider, method, AsyncMock(return_value=None))

        await getattr(tx_store, method)(*args, raise_on_error=True)

        getattr(mock_graph_provider, method).assert_awaited_once_with(
            *args, transaction="txn-123", raise_on_error=True
        )

    @pytest.mark.asyncio
    async def test_get_user_by_source_id(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_user_by_source_id("src1", "conn1")
        mock_graph_provider.get_user_by_source_id.assert_awaited_once_with(
            "src1", "conn1", transaction="txn-123", raise_on_error=False
        )

    @pytest.mark.asyncio
    async def test_get_user_by_source_id_passes_raise_on_error(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_user_by_source_id("src1", "conn1", raise_on_error=True)
        mock_graph_provider.get_user_by_source_id.assert_awaited_once_with(
            "src1", "conn1", transaction="txn-123", raise_on_error=True
        )

    @pytest.mark.asyncio
    async def test_create_record_relation(self, tx_store, mock_graph_provider) -> None:
        await tx_store.create_record_relation("from1", "to1", "BLOCKS")
        mock_graph_provider.create_record_relation.assert_awaited_once_with("from1", "to1", "BLOCKS", transaction="txn-123")

    @pytest.mark.asyncio
    async def test_create_record_group_relation(self, tx_store, mock_graph_provider) -> None:
        await tx_store.create_record_group_relation("rec1", "grp1")
        mock_graph_provider.create_record_group_relation.assert_awaited_once_with("rec1", "grp1", transaction="txn-123")

    @pytest.mark.asyncio
    async def test_get_users_returns_typed_list(self, tx_store, mock_graph_provider) -> None:
        mock_graph_provider.get_users.return_value = []
        result = await tx_store.get_users("org1", active=True)
        assert result == []

    @pytest.mark.asyncio
    async def test_batch_upsert_people(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_people([])
        mock_graph_provider.batch_upsert_people.assert_awaited_once_with([], transaction="txn-123")

    @pytest.mark.asyncio
    async def test_batch_upsert_orgs(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_orgs([])
        mock_graph_provider.batch_upsert_orgs.assert_awaited_once_with([], transaction="txn-123")

    @pytest.mark.asyncio
    async def test_create_sync_point(self, tx_store, mock_graph_provider) -> None:
        await tx_store.create_sync_point("sp1", {"data": "val"})
        mock_graph_provider.upsert_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_sync_point(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_sync_point("sp1")
        # Both providers match syncPointKey by equality, so a key wrapped in a
        # list matches no stored sync point and the delete silently does nothing.
        mock_graph_provider.remove_sync_point.assert_awaited_once_with(
            "sp1", collection="syncPoints", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_read_sync_point(self, tx_store, mock_graph_provider) -> None:
        await tx_store.read_sync_point("sp1")
        mock_graph_provider.get_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_update_sync_point(self, tx_store, mock_graph_provider) -> None:
        await tx_store.update_sync_point("sp1", {"data": "new"})
        mock_graph_provider.upsert_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_record_by_issue_key(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_record_by_issue_key("conn1", "PROJ-123")
        mock_graph_provider.get_record_by_issue_key.assert_awaited_once_with("conn1", "PROJ-123", transaction="txn-123")

    @pytest.mark.asyncio
    async def test_get_records_by_parent(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_records_by_parent("conn1", "parent1", record_type="file")
        mock_graph_provider.get_records_by_parent.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_records_by_record_type(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_records_by_record_type("conn1", "DATABASE")
        mock_graph_provider.get_records_by_record_type.assert_awaited_once_with(
            "conn1", "DATABASE", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_record_path(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_record_path("rec1")
        mock_graph_provider.get_record_path.assert_awaited_once_with("rec1", transaction="txn-123")

    # --- Delegation methods that were previously uncovered ---

    @pytest.mark.asyncio
    async def test_batch_upsert_nodes(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_nodes([{"_key": "n1"}], "records")
        mock_graph_provider.batch_upsert_nodes.assert_awaited_once_with(
            [{"_key": "n1"}], "records", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_record_by_path(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_record_by_path("conn1", ["some","path"], "record_group_id")
        mock_graph_provider.get_record_by_path.assert_awaited_once_with(
            "conn1", ["some","path"], "record_group_id", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_record_group_by_external_id(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_record_group_by_external_id("conn1", "ext1")
        mock_graph_provider.get_record_group_by_external_id.assert_awaited_once_with(
            "conn1", "ext1", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_file_record_by_id(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_file_record_by_id("file1")
        mock_graph_provider.get_file_record_by_id.assert_awaited_once_with("file1", transaction="txn-123")

    @pytest.mark.asyncio
    async def test_get_record_group_by_id(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_record_group_by_id("grp1")
        mock_graph_provider.get_record_group_by_id.assert_awaited_once_with("grp1", transaction="txn-123")

    @pytest.mark.asyncio
    async def test_get_record_group_by_id_returns_a_record_group(self, tx_store, mock_graph_provider) -> None:
        mock_graph_provider.get_record_group_by_id.return_value = {
            "_key": "grp1", "groupName": "Site", "externalGroupId": "ext-1",
            "connectorName": "SHAREPOINT ONLINE", "connectorId": "conn-1", "groupType": "SHAREPOINT_SITE",
        }
        group = await tx_store.get_record_group_by_id("grp1")
        assert group.id == "grp1" and group.name == "Site"

    @pytest.mark.asyncio
    async def test_create_record_groups_relation(self, tx_store, mock_graph_provider) -> None:
        await tx_store.create_record_groups_relation("child1", "parent1")
        mock_graph_provider.create_record_groups_relation.assert_awaited_once_with(
            "child1", "parent1", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_app_user_by_email(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_app_user_by_email("test@test.com", "conn1")
        mock_graph_provider.get_app_user_by_email.assert_awaited_once_with(
            "test@test.com", "conn1", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_record_owner_source_user_email(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_record_owner_source_user_email("rec1")
        mock_graph_provider.get_record_owner_source_user_email.assert_awaited_once_with(
            "rec1", transaction="txn-123", raise_on_error=False
        )

    @pytest.mark.asyncio
    async def test_get_user_by_user_id(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_user_by_user_id("user1")
        mock_graph_provider.get_user_by_user_id.assert_awaited_once_with("user1", raise_on_error=False)

    @pytest.mark.asyncio
    async def test_delete_record_by_external_id(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_record_by_external_id("conn1", "ext1", "user1")
        mock_graph_provider.delete_record_by_external_id.assert_awaited_once_with(
            "conn1", "ext1", "user1", transaction="txn-123", soft_delete=False
        )

    @pytest.mark.asyncio
    async def test_remove_user_access_to_record(self, tx_store, mock_graph_provider) -> None:
        await tx_store.remove_user_access_to_record("conn1", "ext1", "user1")
        mock_graph_provider.remove_user_access_to_record.assert_awaited_once_with(
            "conn1", "ext1", "user1", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_delete_nodes(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_nodes(["k1", "k2"], "records")
        mock_graph_provider.delete_nodes.assert_awaited_with(["k1", "k2"], "records", transaction="txn-123")

    @pytest.mark.asyncio
    async def test_delete_edges_from(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_edges_from("from1", "from_coll", "edge_coll")
        mock_graph_provider.delete_edges_from.assert_awaited_once_with(
            "from1", "from_coll", "edge_coll", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_delete_edges_to(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_edges_to("to1", "to_coll", "edge_coll")
        mock_graph_provider.delete_edges_to.assert_awaited_once_with(
            "to1", "to_coll", "edge_coll", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_delete_edges_to_groups(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_edges_to_groups("from1", "from_coll", "edge_coll")
        mock_graph_provider.delete_edges_to_groups.assert_awaited_once_with(
            "from1", "from_coll", "edge_coll", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_delete_edges_between_collections(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_edges_between_collections("from1", "from_coll", "edge_coll", "to_coll")
        mock_graph_provider.delete_edges_between_collections.assert_awaited_once_with(
            "from1", "from_coll", "edge_coll", "to_coll", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_delete_nodes_and_edges(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_nodes_and_edges(["k1"], "records")
        mock_graph_provider.delete_nodes_and_edges.assert_awaited_once_with(
            ["k1"], "records", graph_name="knowledgeGraph", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_user_group_by_external_id(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_user_group_by_external_id("conn1", "ext1")
        mock_graph_provider.get_user_group_by_external_id.assert_awaited_once_with(
            "conn1", "ext1", transaction="txn-123", raise_on_error=False
        )

    @pytest.mark.asyncio
    async def test_get_user_group_by_external_id_forwards_raise_on_error(self, tx_store, mock_graph_provider) -> None:
        # Dropping this forward would leave the upsert's lookup swallowing
        # again: it would read a failed lookup as "absent" and create a duplicate.
        await tx_store.get_user_group_by_external_id("conn1", "ext1", raise_on_error=True)
        mock_graph_provider.get_user_group_by_external_id.assert_awaited_once_with(
            "conn1", "ext1", transaction="txn-123", raise_on_error=True
        )

    @pytest.mark.asyncio
    async def test_delete_user_group_by_id(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_user_group_by_id("grp1")
        mock_graph_provider.delete_nodes_and_edges.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_app_role_by_external_id(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_app_role_by_external_id("conn1", "role1")
        mock_graph_provider.get_app_role_by_external_id.assert_awaited_once_with(
            "conn1", "role1", transaction="txn-123", raise_on_error=False
        )

    @pytest.mark.asyncio
    async def test_get_app_role_by_external_id_forwards_raise_on_error(self, tx_store, mock_graph_provider) -> None:
        # Dropping this forward would leave the upsert's lookup swallowing
        # again: it would read a failed lookup as "absent" and create a duplicate.
        await tx_store.get_app_role_by_external_id("conn1", "role1", raise_on_error=True)
        mock_graph_provider.get_app_role_by_external_id.assert_awaited_once_with(
            "conn1", "role1", transaction="txn-123", raise_on_error=True
        )

    @pytest.mark.asyncio
    async def test_get_users_with_data(self, tx_store, mock_graph_provider) -> None:
        mock_user = {"_key": "u1", "email": "test@test.com", "firstName": "Test", "lastName": "User",
                     "orgId": "org1", "status": "active", "createdAtTimestamp": 123, "updatedAtTimestamp": 123}
        mock_graph_provider.get_users.return_value = [mock_user]
        result = await tx_store.get_users("org1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_get_app_users_with_data(self, tx_store, mock_graph_provider) -> None:
        mock_app_user = {"_key": "au1", "email": "test@test.com", "firstName": "Test", "lastName": "User",
                         "fullName": "Test User", "orgId": "org1", "connectorId": "conn1",
                         "sourceUserId": "src1", "appName": "UNKNOWN",
                         "createdAtTimestamp": 123, "updatedAtTimestamp": 123}
        mock_graph_provider.get_app_users.return_value = [mock_app_user]
        result = await tx_store.get_app_users("org1", "conn1")
        assert len(result) == 1

    @pytest.mark.asyncio
    async def test_get_app_users_leaves_out_a_membership_the_source_names_no_user_for(
        self, tx_store, mock_graph_provider,
    ) -> None:
        member = {"_key": "au1", "email": "member@test.com", "fullName": "Member", "orgId": "org1",
                  "connectorId": "conn1", "sourceUserId": "src1", "appName": "UNKNOWN"}
        # An external collaborator's membership (ensure_app_membership): both graph
        # stores answer a null sourceUserId for it
        external = {"_key": "u2", "email": "outsider@test.com", "fullName": "Outsider", "orgId": "org1",
                    "connectorId": "conn1", "sourceUserId": None, "appName": "UNKNOWN"}
        mock_graph_provider.get_app_users.return_value = [external, member]

        result = await tx_store.get_app_users("org1", "conn1")

        assert [u.email for u in result] == ["member@test.com"]

    @pytest.mark.asyncio
    async def test_get_user_groups(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_user_groups("conn1", "org1")
        mock_graph_provider.get_user_groups.assert_awaited_once_with(
            "conn1", "org1", transaction="txn-123", raise_on_error=False
        )

    @pytest.mark.asyncio
    async def test_batch_create_user_app_edges(self, tx_store, mock_graph_provider) -> None:
        result = await tx_store.batch_create_user_app_edges([{"edge": "data"}])
        assert result == 5
        mock_graph_provider.batch_create_user_app_edges.assert_awaited_once_with([{"edge": "data"}])

    @pytest.mark.asyncio
    async def test_batch_upsert_user_groups(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_user_groups([])
        mock_graph_provider.batch_upsert_user_groups.assert_awaited_once_with([], transaction="txn-123")

    @pytest.mark.asyncio
    async def test_batch_upsert_app_roles(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_app_roles([])
        mock_graph_provider.batch_upsert_app_roles.assert_awaited_once_with([], transaction="txn-123")

    @pytest.mark.asyncio
    async def test_batch_upsert_app_users(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_app_users([], "org-1")
        mock_graph_provider.batch_upsert_app_users.assert_awaited_once_with([], transaction="txn-123", org_id="org-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("app", [None, {"_key": "c1", "status": "DELETING"}])
    async def test_app_users_of_a_gone_or_deleting_connector_are_not_written(
        self, tx_store, mock_graph_provider, app,
    ) -> None:
        """A sync that outlives the delete must not write the app back (the providers stub a missing one)."""
        mock_graph_provider.get_document = AsyncMock(return_value=app)
        await tx_store.batch_upsert_app_users([MagicMock(connector_id="c1")], "org-1")
        mock_graph_provider.get_document.assert_awaited_once_with(
            "c1", CollectionNames.APPS.value, transaction="txn-123", raise_on_error=True,
        )
        mock_graph_provider.batch_upsert_app_users.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_app_users_of_a_live_connector_are_written(self, tx_store, mock_graph_provider) -> None:
        mock_graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "status": None})
        users = [MagicMock(connector_id="c1")]
        await tx_store.batch_upsert_app_users(users, "org-1")
        mock_graph_provider.batch_upsert_app_users.assert_awaited_once_with(users, transaction="txn-123", org_id="org-1")

    @pytest.mark.asyncio
    async def test_get_first_user_with_permission_to_node(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_first_user_with_permission_to_node("node1", "records")
        mock_graph_provider.get_first_user_with_permission_to_node.assert_awaited_once_with(
            "node1", "records", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_users_with_permission_to_node(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_users_with_permission_to_node("node1", "records")
        mock_graph_provider.get_users_with_permission_to_node.assert_awaited_once_with(
            "node1", "records", transaction="txn-123", raise_on_error=False
        )

    @pytest.mark.asyncio
    async def test_get_edge(self, tx_store, mock_graph_provider) -> None:
        mock_graph_provider.get_edge = AsyncMock(return_value=None)
        await tx_store.get_edge("from1", "from_coll", "to1", "to_coll", "edge_coll")
        mock_graph_provider.get_edge.assert_awaited_once_with(
            "from1", "from_coll", "to1", "to_coll", "edge_coll",
            transaction="txn-123", raise_on_error=False,
        )

    @pytest.mark.asyncio
    async def test_get_edge_passes_raise_on_error(self, tx_store, mock_graph_provider) -> None:
        mock_graph_provider.get_edge = AsyncMock(return_value=None)
        await tx_store.get_edge("from1", "from_coll", "to1", "to_coll", "edge_coll", raise_on_error=True)
        assert mock_graph_provider.get_edge.await_args.kwargs["raise_on_error"] is True

    @pytest.mark.asyncio
    async def test_get_record_by_conversation_index(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_record_by_conversation_index("conn1", "idx1", "thread1", "org1", "user1")
        mock_graph_provider.get_record_by_conversation_index.assert_awaited_once_with(
            "conn1", "idx1", "thread1", "org1", "user1", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_record_by_weburl(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_record_by_weburl("https://example.com", org_id="org1")
        mock_graph_provider.get_record_by_weburl.assert_awaited_once_with(
            "https://example.com", "org1", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_app_creator_user(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_app_creator_user("conn1")
        mock_graph_provider.get_app_creator_user.assert_awaited_once_with("conn1", transaction="txn-123")

    @pytest.mark.asyncio
    async def test_create_inherit_permissions_relation_record_group(self, tx_store, mock_graph_provider) -> None:
        await tx_store.create_inherit_permissions_relation_record_group("rec1", "grp1")
        mock_graph_provider.create_inherit_permissions_relation_record_group.assert_awaited_once_with(
            "rec1", "grp1", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_delete_inherit_permissions_relation_record_group(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_inherit_permissions_relation_record_group("rec1", "grp1")
        mock_graph_provider.delete_inherit_permissions_relation_record_group.assert_awaited_once_with(
            "rec1", "grp1", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_create_inherit_permissions_relation_record(self, tx_store, mock_graph_provider) -> None:
        await tx_store.create_inherit_permissions_relation_record("child1", "parent1")
        mock_graph_provider.batch_create_edges.assert_awaited_once()
        call_args = mock_graph_provider.batch_create_edges.call_args
        edges = call_args[0][0]
        assert len(edges) == 1
        assert edges[0]["from_id"] == "child1"
        assert edges[0]["to_id"] == "parent1"
        # Both ends are records. This went unasserted for a long time, and the
        # helper meanwhile pointed its target at RECORD_GROUPS — an edge into
        # the wrong collection entirely.
        assert edges[0]["from_collection"] == CollectionNames.RECORDS.value
        assert edges[0]["to_collection"] == CollectionNames.RECORDS.value

    @pytest.mark.asyncio
    async def test_delete_inherit_permissions_relation_record(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_inherit_permissions_relation_record("child1", "parent1")
        mock_graph_provider.delete_edge.assert_awaited_once_with(
            "child1",
            CollectionNames.RECORDS.value,
            "parent1",
            CollectionNames.RECORDS.value,
            CollectionNames.INHERIT_PERMISSIONS.value,
            transaction="txn-123",
        )

    @pytest.mark.asyncio
    async def test_get_sync_point(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_sync_point("sp1")
        mock_graph_provider.get_sync_point.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_all_orgs(self, tx_store, mock_graph_provider) -> None:
        result = await tx_store.get_all_orgs()
        assert result == []
        mock_graph_provider.get_all_orgs.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_all_orgs_passes_raise_on_error(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_all_orgs(is_external=True, raise_on_error=True)
        mock_graph_provider.get_all_orgs.assert_awaited_once_with(
            active=True, is_external=True, transaction="txn-123", raise_on_error=True
        )

    @pytest.mark.asyncio
    async def test_create_user_groups(self, tx_store, mock_graph_provider) -> None:
        group = MagicMock()
        group.to_arango_base_user_group.return_value = {"_key": "g1"}
        await tx_store.create_user_groups([group])
        mock_graph_provider.batch_upsert_nodes.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_users(self, tx_store, mock_graph_provider) -> None:
        user = MagicMock()
        user.to_arango_base_user.return_value = {"_key": "u1"}
        await tx_store.create_users([user])
        mock_graph_provider.batch_upsert_nodes.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_orgs(self, tx_store, mock_graph_provider) -> None:
        org = MagicMock()
        org.to_arango_base_org.return_value = {"_key": "o1"}
        await tx_store.create_orgs([org])
        mock_graph_provider.batch_upsert_nodes.assert_awaited_once()

    # Note: create_domains, create_anyone, create_anyone_with_link, create_anyone_same_org
    # reference CollectionNames enum values (DOMAINS, ANYONE, etc.) that don't exist,
    # so those methods are dead code and not testable.

    @pytest.mark.asyncio
    async def test_batch_create_edges(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_create_edges([{"edge": "data"}], "edge_coll")
        mock_graph_provider.batch_create_edges.assert_awaited_once_with(
            [{"edge": "data"}], collection="edge_coll", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_batch_delete_edges(self, tx_store, mock_graph_provider) -> None:
        result = await tx_store.batch_delete_edges([{"_key": "e1"}], "edge_coll")
        assert result == 0
        mock_graph_provider.batch_delete_edges.assert_awaited_once_with(
            [{"_key": "e1"}], collection="edge_coll", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_batch_upsert_node_relations(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_node_relations([{"from_id": "a", "to_id": "b"}])
        mock_graph_provider.batch_upsert_node_relations.assert_awaited_once_with(
            [{"from_id": "a", "to_id": "b"}], transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_batch_create_entity_relations(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_create_entity_relations([{"edge": "data"}])
        mock_graph_provider.batch_create_entity_relations.assert_awaited_once_with(
            [{"edge": "data"}], transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_edges_to_node(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_edges_to_node("node1", "edge_coll")
        mock_graph_provider.get_edges_to_node.assert_awaited_once_with(
            "node1", "edge_coll", transaction="txn-123", raise_on_error=False
        )

    @pytest.mark.asyncio
    async def test_get_edges_to_node_passes_raise_on_error(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_edges_to_node("node1", "edge_coll", raise_on_error=True)
        mock_graph_provider.get_edges_to_node.assert_awaited_once_with(
            "node1", "edge_coll", transaction="txn-123", raise_on_error=True
        )

    @pytest.mark.asyncio
    async def test_get_edges_from_node(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_edges_from_node("node1", "edge_coll")
        mock_graph_provider.get_edges_from_node.assert_awaited_once_with(
            "node1", "edge_coll", transaction="txn-123", raise_on_error=False
        )

    @pytest.mark.asyncio
    async def test_get_edges_from_node_passes_raise_on_error(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_edges_from_node("node1", "edge_coll", raise_on_error=True)
        mock_graph_provider.get_edges_from_node.assert_awaited_once_with(
            "node1", "edge_coll", transaction="txn-123", raise_on_error=True
        )

    @pytest.mark.asyncio
    async def test_get_edges_from_node_with_target_name(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_edges_from_node_with_target_name("node1", "edge_coll", raise_on_error=True)
        mock_graph_provider.get_edges_from_node_with_target_name.assert_awaited_once_with(
            "node1", "edge_coll", transaction="txn-123", raise_on_error=True
        )

    @pytest.mark.asyncio
    async def test_get_related_node_field(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_related_node_field("node1", "edge_coll", "target_coll", "name", direction="outbound")
        mock_graph_provider.get_related_node_field.assert_awaited_once_with(
            "node1", "edge_coll", "target_coll", "name", "outbound", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_delete_records_and_relations(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_records_and_relations("rec1", hard_delete=True)
        mock_graph_provider.delete_records_and_relations.assert_awaited_once_with(
            "rec1", hard_delete=True, transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_graph_data_store_delete_records_recursive(self, tx_store, mock_graph_provider) -> None:
        """Transaction store forwards recursive deletes to the graph provider."""
        await tx_store.delete_records_recursive(["r1", "r2"], "kb-1")
        mock_graph_provider.delete_records_recursive.assert_awaited_once_with(
            ["r1", "r2"], "kb-1", transaction="txn-123", cascade_children=True, within_folder_id=None,
            include_trashed_roots=False,
        )

    @pytest.mark.asyncio
    async def test_graph_data_store_forwards_the_folder_scope(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_records_recursive(["r1"], "kb-1", within_folder_id="f1")
        mock_graph_provider.delete_records_recursive.assert_awaited_once_with(
            ["r1"], "kb-1", transaction="txn-123", cascade_children=True, within_folder_id="f1",
            include_trashed_roots=False,
        )

    @pytest.mark.asyncio
    async def test_graph_data_store_delete_single_record(self, tx_store, mock_graph_provider) -> None:
        await tx_store.delete_single_record("r1")
        mock_graph_provider.delete_single_record.assert_awaited_once_with(
            "r1", transaction="txn-123"
        )

    @pytest.mark.asyncio
    async def test_get_nodes_by_field_in(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_nodes_by_field_in("records", "status", ["active"], return_fields=["_key"])
        mock_graph_provider.get_nodes_by_field_in.assert_awaited_once_with(
            "records", "status", ["active"], ["_key"], transaction="txn-123", raise_on_error=False
        )

    @pytest.mark.asyncio
    async def test_get_nodes_by_field_in_forwards_raise_on_error(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_nodes_by_field_in("records", "status", ["active"], raise_on_error=True)
        assert mock_graph_provider.get_nodes_by_field_in.await_args.kwargs["raise_on_error"] is True

    @pytest.mark.asyncio
    async def test_remove_nodes_by_field(self, tx_store, mock_graph_provider) -> None:
        result = await tx_store.remove_nodes_by_field("records", "status", "deleted")
        assert result == 0
        mock_graph_provider.remove_nodes_by_field.assert_awaited_once_with(
            "records", "status", field_value="deleted", transaction="txn-123"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("value", ["deleted", None, 0, False])
    async def test_remove_nodes_by_field_fits_provider_signature(self, value) -> None:
        provider = create_autospec(IGraphDBProvider, instance=True)
        provider.logger = logging.getLogger("test_graph")
        provider.remove_nodes_by_field.return_value = 1

        assert await GraphTransactionStore(provider, "txn-123").remove_nodes_by_field(
            "records", "status", value
        ) == 1

    @pytest.mark.asyncio
    async def test_get_nodes_by_filters(self, tx_store, mock_graph_provider) -> None:
        await tx_store.get_nodes_by_filters("records", {"status": "active"}, return_fields=["_key"])
        mock_graph_provider.get_nodes_by_filters.assert_awaited_once_with(
            collection="records", filters={"status": "active"}, return_fields=["_key"], transaction="txn-123",
            raise_on_error=False,
        )


class TestGraphTransactionStoreUserGroupHierarchy:
    """Tests for create_user_group_hierarchy."""

    @pytest.fixture
    def tx_store(self, mock_graph_provider):
        return GraphTransactionStore(mock_graph_provider, "txn-123")

    @pytest.mark.asyncio
    async def test_hierarchy_child_not_found(self, tx_store, mock_graph_provider) -> None:
        mock_graph_provider.get_user_group_by_external_id.return_value = None
        result = await tx_store.create_user_group_hierarchy("child1", "parent1", "conn1")
        assert result is False

    @pytest.mark.asyncio
    async def test_hierarchy_parent_not_found(self, tx_store, mock_graph_provider) -> None:
        child = MagicMock(id="child_id", name="child_name")
        mock_graph_provider.get_user_group_by_external_id.side_effect = [child, None]
        result = await tx_store.create_user_group_hierarchy("child1", "parent1", "conn1")
        assert result is False

    @pytest.mark.asyncio
    async def test_hierarchy_success(self, tx_store, mock_graph_provider) -> None:
        child = MagicMock(id="child_id", name="child_name")
        parent = MagicMock(id="parent_id", name="parent_name")
        mock_graph_provider.get_user_group_by_external_id.side_effect = [child, parent]
        result = await tx_store.create_user_group_hierarchy("child1", "parent1", "conn1")
        assert result is True
        mock_graph_provider.batch_create_edges.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_hierarchy_exception_returns_false(self, tx_store, mock_graph_provider) -> None:
        mock_graph_provider.get_user_group_by_external_id.side_effect = RuntimeError("db error")
        result = await tx_store.create_user_group_hierarchy("child1", "parent1", "conn1")
        assert result is False


class TestGraphTransactionStoreUserGroupMembership:
    """Tests for create_user_group_membership."""

    @pytest.fixture
    def tx_store(self, mock_graph_provider):
        return GraphTransactionStore(mock_graph_provider, "txn-123")

    @pytest.mark.asyncio
    async def test_membership_user_not_found(self, tx_store, mock_graph_provider) -> None:
        mock_graph_provider.get_user_by_source_id.return_value = None
        result = await tx_store.create_user_group_membership("user1", "group1", "conn1")
        assert result is False

    @pytest.mark.asyncio
    async def test_membership_group_not_found(self, tx_store, mock_graph_provider) -> None:
        user = MagicMock(id="user_id", email="test@example.com")
        mock_graph_provider.get_user_by_source_id.return_value = user
        mock_graph_provider.get_user_group_by_external_id.return_value = None
        result = await tx_store.create_user_group_membership("user1", "group1", "conn1")
        assert result is False

    @pytest.mark.asyncio
    async def test_membership_success(self, tx_store, mock_graph_provider) -> None:
        user = MagicMock(id="user_id", email="test@example.com")
        group = MagicMock(id="group_id", name="group_name")
        mock_graph_provider.get_user_by_source_id.return_value = user
        mock_graph_provider.get_user_group_by_external_id.return_value = group
        result = await tx_store.create_user_group_membership("user1", "group1", "conn1")
        assert result is True
        mock_graph_provider.batch_create_edges.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_membership_exception_returns_false(self, tx_store, mock_graph_provider) -> None:
        mock_graph_provider.get_user_by_source_id.side_effect = RuntimeError("db error")
        result = await tx_store.create_user_group_membership("user1", "group1", "conn1")
        assert result is False


class TestGraphTransactionStoreRecordGroupPermissions:
    """Tests for batch_upsert_record_group_permissions."""

    @pytest.fixture
    def tx_store(self, mock_graph_provider):
        return GraphTransactionStore(mock_graph_provider, "txn-123")

    @pytest.mark.asyncio
    async def test_empty_permissions_returns_early(self, tx_store, mock_graph_provider) -> None:
        await tx_store.batch_upsert_record_group_permissions("grp1", [], "conn1", "org-1")
        mock_graph_provider.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_user_permission_user_not_found_skipped(self, tx_store, mock_graph_provider) -> None:
        perm = MagicMock()
        perm.entity_type.value = "USER"
        perm.email = "missing@example.com"
        mock_graph_provider.get_user_by_email.return_value = None

        await tx_store.batch_upsert_record_group_permissions("grp1", [perm], "conn1", "org-1")
        mock_graph_provider.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_user_permission_success(self, tx_store, mock_graph_provider) -> None:
        user = MagicMock(id="user_id")
        mock_graph_provider.get_user_by_email.return_value = user

        perm = MagicMock()
        perm.entity_type.value = "USER"
        perm.email = "user@example.com"
        perm.to_arango_permission = MagicMock(return_value={"edge": "data"})

        await tx_store.batch_upsert_record_group_permissions("grp1", [perm], "conn1", "org-1")
        mock_graph_provider.batch_create_edges.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_group_permission_group_not_found_skipped(self, tx_store, mock_graph_provider) -> None:
        perm = MagicMock()
        perm.entity_type.value = "GROUP"
        perm.external_id = "missing_group"
        mock_graph_provider.get_user_group_by_external_id.return_value = None

        await tx_store.batch_upsert_record_group_permissions("grp1", [perm], "conn1", "org-1")
        mock_graph_provider.batch_create_edges.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_group_permission_success(self, tx_store, mock_graph_provider) -> None:
        group = MagicMock(id="group_id")
        mock_graph_provider.get_user_group_by_external_id.return_value = group

        perm = MagicMock()
        perm.entity_type.value = "GROUP"
        perm.external_id = "ext_group_1"
        perm.to_arango_permission = MagicMock(return_value={"edge": "data"})

        await tx_store.batch_upsert_record_group_permissions("grp1", [perm], "conn1", "org-1")
        mock_graph_provider.batch_create_edges.assert_awaited_once()


class TestGraphDataStore:
    """Tests for GraphDataStore transaction context manager."""

    @pytest.mark.asyncio
    async def test_transaction_commits_on_success(self, mock_graph_provider) -> None:
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)

        async with store.transaction() as tx_store:
            assert isinstance(tx_store, GraphTransactionStore)
            assert tx_store.txn == "txn-123"

        mock_graph_provider.commit_transaction.assert_awaited_once_with("txn-123")
        mock_graph_provider.rollback_transaction.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_explicit_reaches_the_provider_only_when_a_caller_sets_it(self, mock_graph_provider) -> None:
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)

        async with store.transaction():
            pass
        async with store.transaction(explicit=True):
            pass

        first, second = mock_graph_provider.begin_transaction.await_args_list
        assert "explicit" not in first.kwargs
        assert second.kwargs["explicit"] is True

    @pytest.mark.asyncio
    async def test_the_store_says_whether_its_transaction_was_asked_to_be_explicit(self, mock_graph_provider) -> None:
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)
        mock_graph_provider.opens_explicit_transaction = MagicMock(side_effect=lambda e: e is True)

        async with store.transaction() as by_default:
            assert by_default.explicit is False
        async with store.transaction(explicit=True) as asked:
            assert asked.explicit is True

    @pytest.mark.asyncio
    async def test_the_store_follows_the_provider_when_the_caller_does_not_ask(self, mock_graph_provider) -> None:
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)
        mock_graph_provider.opens_explicit_transaction = MagicMock(return_value=True)

        async with store.transaction() as by_default:
            assert by_default.explicit is True
        mock_graph_provider.opens_explicit_transaction.assert_called_once_with(None)

    @pytest.mark.asyncio
    async def test_transaction_rolls_back_on_exception(self, mock_graph_provider) -> Never:
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)

        with pytest.raises(ValueError, match="test error"):
            async with store.transaction():
                raise ValueError("test error")

        mock_graph_provider.rollback_transaction.assert_awaited_once_with("txn-123")
        mock_graph_provider.commit_transaction.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_write_conflict_rollback_is_not_logged_as_an_error(self, mock_graph_provider) -> None:
        mock_graph_provider.is_write_conflict = MagicMock(return_value=True)
        logger = MagicMock()
        store = GraphDataStore(logger, mock_graph_provider)

        with pytest.raises(RuntimeError):
            async with store.transaction():
                raise RuntimeError("DeadlockDetected")

        logger.error.assert_not_called()
        logger.warning.assert_called()
        mock_graph_provider.rollback_transaction.assert_awaited_once_with("txn-123")

    @pytest.mark.asyncio
    async def test_a_deadlock_the_retried_call_reports_is_info_until_its_last_attempt(
        self, mock_graph_provider, monkeypatch,
    ) -> None:
        """retry_on_deadlock warns for each retry, so the transaction's own line is INFO while a retry is
        pending; on the last attempt, where nothing runs it again, it is still a warning."""
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        mock_graph_provider.is_write_conflict = MagicMock(return_value=True)
        logger = MagicMock()
        store = GraphDataStore(logger, mock_graph_provider)

        @retry_on_deadlock(max_retries=3)
        async def write() -> None:
            async with store.transaction():
                raise create_deadlock_error()

        with pytest.raises(Exception, match="DeadlockDetected"):
            await write()

        line = "Transaction hit a write conflict, rolling back: %s"
        levels = [name for name, args, _ in logger.mock_calls if args[:1] == (line,)]
        assert levels == ["info", "info", "warning"]
        logger.error.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_conflict_the_retried_call_does_not_retry_stays_a_warning(self, mock_graph_provider) -> None:
        """Not a Neo4j deadlock: the decorator retries it only when its instance's store calls it transient,
        which the transaction cannot tell, so its line keeps the warning."""
        mock_graph_provider.is_write_conflict = MagicMock(return_value=True)
        logger = MagicMock()
        store = GraphDataStore(logger, mock_graph_provider)

        @retry_on_deadlock(max_retries=3)
        async def write() -> None:
            async with store.transaction():
                raise RuntimeError("[1200] write-write conflict")

        with pytest.raises(RuntimeError, match="1200"):
            await write()

        line = "Transaction hit a write conflict, rolling back: %s"
        assert [c.args[0] for c in logger.warning.call_args_list].count(line) == 1
        assert line not in [c.args[0] for c in logger.info.call_args_list]

    @pytest.mark.asyncio
    async def test_execute_in_transaction(self, mock_graph_provider) -> None:
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)

        async def my_func(tx_store) -> str:
            return "result"

        result = await store.execute_in_transaction(my_func)
        assert result == "result"
        mock_graph_provider.commit_transaction.assert_awaited_once()

class TestDeadlockDetection:
    """Tests for _is_deadlock_error function."""

    def test_detects_deadlock_error(self) -> None:
        assert _is_deadlock_error(create_deadlock_error()) is True

    def test_rejects_non_deadlock_error(self) -> None:
        assert _is_deadlock_error(RuntimeError("Some other error")) is False

    def test_rejects_regular_exception(self) -> None:
        assert _is_deadlock_error(ValueError("regular error")) is False

    def test_detects_a_deadlock_behind_a_later_error(self) -> None:
        """The Neo4j driver answers each statement after a failed one with
        "Transaction failed", raised from the failure."""
        later = RuntimeError("Transaction failed")
        later.__cause__ = create_deadlock_error()
        assert _is_deadlock_error(later) is True

    def test_detects_a_deadlock_another_error_was_raised_while_handling(self) -> None:
        try:
            try:
                raise create_deadlock_error()
            except Exception:
                raise RuntimeError("rollback failed")  # noqa: B904
        except RuntimeError as later:
            assert _is_deadlock_error(later) is True

    def test_a_chain_that_loops_ends(self) -> None:
        first, second = RuntimeError("a"), RuntimeError("b")
        first.__cause__, second.__cause__ = second, first
        assert _is_deadlock_error(first) is False


class TestEndsExplicitTransaction:
    def test_a_failure_the_neo4j_server_or_driver_reported_ends_it(self) -> None:
        neo4j_exceptions = pytest.importorskip("neo4j.exceptions")
        ends = graph_data_store_module.ends_explicit_transaction
        assert ends(neo4j_exceptions.ClientError("constraint")) is True
        assert ends(neo4j_exceptions.ServiceUnavailable("gone")) is True

    def test_another_failure_leaves_it_open(self) -> None:
        assert graph_data_store_module.ends_explicit_transaction(ValueError("bad edge")) is False


class TestRetryOnDeadlockDecorator:
    """Tests for the @retry_on_deadlock decorator."""

    @pytest.fixture(autouse=True)
    def _no_backoff(self, monkeypatch) -> None:
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())

    @pytest.mark.asyncio
    async def test_succeeds_without_retry(self) -> None:
        """Test that a successful function is not retried."""
        call_count = 0

        @retry_on_deadlock()
        async def my_func() -> str:
            nonlocal call_count
            call_count += 1
            return "success"

        result = await my_func()
        assert result == "success"
        assert call_count == 1

    @pytest.mark.asyncio
    async def test_will_retry_until_the_last_attempt(self) -> None:
        """A handler inside the call can tell a failure the decorator runs again
        from the one it raises, and outside any retried call nothing retries."""
        seen = []

        @retry_on_deadlock(max_retries=3)
        async def my_func() -> Never:
            error = create_deadlock_error()
            seen.append(will_retry(None, error))
            raise error

        with pytest.raises(Exception, match="DeadlockDetected"):
            await my_func()
        assert seen == [True, True, False]
        assert will_retry(None, create_deadlock_error()) is False

    @pytest.mark.asyncio
    async def test_will_retry_is_false_for_a_failure_the_decorator_raises_at_once(self) -> None:
        seen = []

        @retry_on_deadlock()
        async def my_func() -> Never:
            error = ValueError("bad edge")
            seen.append(will_retry(None, error))
            raise error

        with pytest.raises(ValueError):
            await my_func()
        assert seen == [False]

    @pytest.mark.asyncio
    async def test_a_nested_retried_call_leaves_the_outer_attempt_as_it_was(self) -> None:
        seen = []

        @retry_on_deadlock(max_retries=1)
        async def inner() -> None:
            return None

        @retry_on_deadlock(max_retries=2)
        async def outer() -> Never:
            await inner()
            error = create_deadlock_error()
            seen.append(will_retry(None, error))
            raise error

        with pytest.raises(Exception, match="DeadlockDetected"):
            await outer()
        assert seen == [True, False]

    @pytest.mark.asyncio
    async def test_a_nested_retried_call_that_fails_leaves_the_outer_attempt_as_it_was(self) -> None:
        seen = []

        @retry_on_deadlock(max_retries=1)
        async def inner() -> Never:
            raise create_deadlock_error()

        @retry_on_deadlock(max_retries=2)
        async def outer() -> Never:
            with contextlib.suppress(Exception):
                await inner()
            error = create_deadlock_error()
            seen.append(will_retry(None, error))
            raise error

        with pytest.raises(Exception, match="DeadlockDetected"):
            await outer()
        assert seen == [True, False]

    @pytest.mark.asyncio
    async def test_retries_on_single_deadlock(self) -> None:
        """Test that function retries once on deadlock and succeeds."""
        call_count = 0

        @retry_on_deadlock()
        async def my_func() -> str:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise create_deadlock_error()
            return "success"

        result = await my_func()
        assert result == "success"
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_retries_multiple_times(self) -> None:
        """Test that function retries multiple times before succeeding."""
        call_count = 0

        @retry_on_deadlock(max_retries=3)
        async def my_func() -> str:
            nonlocal call_count
            call_count += 1
            if call_count < 3:
                raise create_deadlock_error()
            return "success"

        result = await my_func()
        assert result == "success"
        assert call_count == 3

    @pytest.mark.asyncio
    async def test_fails_after_max_retries(self) -> None:
        """Test that function fails after exhausting all retries."""
        call_count = 0

        @retry_on_deadlock(max_retries=3)
        async def my_func() -> Never:
            nonlocal call_count
            call_count += 1
            raise create_deadlock_error()

        with pytest.raises(Exception, match="DeadlockDetected"):
            await my_func()

        assert call_count == 3

    @pytest.mark.asyncio
    async def test_non_deadlock_error_not_retried(self) -> None:
        """Test that non-deadlock errors propagate immediately."""
        call_count = 0

        @retry_on_deadlock()
        async def my_func() -> Never:
            nonlocal call_count
            call_count += 1
            raise RuntimeError("Some other database error")

        with pytest.raises(RuntimeError, match="Some other database error"):
            await my_func()

        assert call_count == 1

    @pytest.mark.asyncio
    async def test_exponential_backoff(self) -> None:
        """Test that retries use exponential backoff timing."""
        @retry_on_deadlock(max_retries=4)
        async def my_func() -> Never:
            raise create_deadlock_error()

        with patch('app.connectors.core.base.data_store.graph_data_store.asyncio.sleep',
                   new_callable=AsyncMock) as mock_sleep, \
             patch('app.connectors.core.base.data_store.graph_data_store.random.uniform',
                   side_effect=lambda low, high: (low + high) / 2):
            with contextlib.suppress(Exception):
                await my_func()

            # 4 attempts means 3 sleeps (between attempts)
            assert mock_sleep.await_count == 3
            sleep_calls = [call.args[0] for call in mock_sleep.await_args_list]
            assert sleep_calls == pytest.approx([0.5, 1.0, 2.0])

    @pytest.mark.asyncio
    async def test_custom_max_retries(self) -> None:
        """Test that custom max_retries is respected."""
        call_count = 0

        @retry_on_deadlock(max_retries=5)
        async def my_func() -> Never:
            nonlocal call_count
            call_count += 1
            raise create_deadlock_error()

        with contextlib.suppress(Exception):
            await my_func()

        assert call_count == 5

    @pytest.mark.asyncio
    async def test_preserves_function_name(self) -> None:
        """Test that the decorator preserves the original function name."""
        @retry_on_deadlock()
        async def my_special_function() -> None:
            pass

        assert my_special_function.__name__ == "my_special_function"

    @pytest.mark.asyncio
    async def test_passes_args_and_kwargs(self) -> None:
        """Test that arguments are correctly passed through on retries."""
        call_count = 0
        received_args = []

        @retry_on_deadlock()
        async def my_func(a, b, key=None) -> str:
            nonlocal call_count
            call_count += 1
            received_args.append((a, b, key))
            if call_count == 1:
                raise create_deadlock_error()
            return "success"

        result = await my_func("x", "y", key="z")
        assert result == "success"
        assert call_count == 2
        # Both attempts should receive the same arguments
        assert received_args == [("x", "y", "z"), ("x", "y", "z")]

    @pytest.mark.asyncio
    async def test_works_with_transaction_context_manager(self, mock_graph_provider) -> None:
        """Test decorator works with real transaction context manager usage pattern."""
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)
        call_count = 0

        @retry_on_deadlock()
        async def process_data() -> str:
            nonlocal call_count
            call_count += 1
            async with store.transaction():
                if call_count == 1:
                    raise create_deadlock_error()
                return "done"

        result = await process_data()
        assert result == "done"
        assert call_count == 2
        # Two transactions opened (one rolled back, one committed)
        assert mock_graph_provider.begin_transaction.await_count == 2
        assert mock_graph_provider.commit_transaction.await_count == 1
        assert mock_graph_provider.rollback_transaction.await_count == 1


class TestGraphDataStoreTransaction:
    """Tests for GraphDataStore.transaction() context manager (no retry)."""

    @pytest.mark.asyncio
    async def test_transaction_commits_on_success(self, mock_graph_provider) -> None:
        """Test that a successful transaction commits."""
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)

        async with store.transaction() as tx_store:
            assert isinstance(tx_store, GraphTransactionStore)

        mock_graph_provider.begin_transaction.assert_awaited_once()
        mock_graph_provider.commit_transaction.assert_awaited_once()
        mock_graph_provider.rollback_transaction.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_transaction_rollback_on_error(self, mock_graph_provider) -> Never:
        """Test that a failed transaction rolls back."""
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)

        with pytest.raises(RuntimeError, match="test error"):
            async with store.transaction():
                raise RuntimeError("test error")

        mock_graph_provider.begin_transaction.assert_awaited_once()
        mock_graph_provider.commit_transaction.assert_not_awaited()
        mock_graph_provider.rollback_transaction.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_failed_commit_aborts_and_raises_the_commit_error(self, mock_graph_provider) -> None:
        """ArangoDB's commit only raises, leaving the stream transaction open
        with its locks until the idle timeout, so the helper aborts it."""
        mock_graph_provider.commit_transaction = AsyncMock(side_effect=RuntimeError("commit refused"))
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)

        with pytest.raises(RuntimeError, match="commit refused"):
            async with store.transaction():
                pass

        mock_graph_provider.commit_transaction.assert_awaited_once_with("txn-123")
        mock_graph_provider.rollback_transaction.assert_awaited_once_with("txn-123")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("abort_error", [
        ValueError("Transaction txn-123 not found"),
        RuntimeError("Failed to abort transaction: connection reset"),
    ])
    async def test_a_failing_abort_after_a_failed_commit_does_not_mask_it(
        self, mock_graph_provider, abort_error: Exception
    ) -> None:
        """Neo4j forgets the transaction in commit's finally, so its abort
        answers ValueError; either way the caller sees the commit failure."""
        mock_graph_provider.commit_transaction = AsyncMock(side_effect=RuntimeError("commit refused"))
        mock_graph_provider.rollback_transaction = AsyncMock(side_effect=abort_error)
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)

        with pytest.raises(RuntimeError, match="commit refused"):
            async with store.transaction():
                pass

        mock_graph_provider.rollback_transaction.assert_awaited_once_with("txn-123")

    @pytest.mark.asyncio
    async def test_a_cancellation_during_commit_aborts_and_stays_a_cancellation(
        self, mock_graph_provider
    ) -> None:
        mock_graph_provider.commit_transaction = AsyncMock(side_effect=asyncio.CancelledError())
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)

        with pytest.raises(asyncio.CancelledError):
            async with store.transaction():
                pass

        mock_graph_provider.rollback_transaction.assert_awaited_once_with("txn-123")


# ============================================================================
# Slack diff: GraphTransactionStore.find_slack_burst_record_by_ts
# ============================================================================

class TestGraphTransactionStoreFindSlackBurst:
    @pytest.mark.asyncio
    async def test_delegates_to_graph_provider(self):
        from unittest.mock import AsyncMock, MagicMock

        from app.connectors.core.base.data_store.graph_data_store import (
            GraphTransactionStore,
        )
        from app.models.entities import Record

        mock_record = MagicMock(spec=Record)
        mock_graph = MagicMock()
        mock_graph.find_slack_burst_record_by_ts = AsyncMock(return_value=mock_record)

        store = GraphTransactionStore.__new__(GraphTransactionStore)
        store.graph_provider = mock_graph
        store.txn = "txn-token"

        result = await store.find_slack_burst_record_by_ts(
            connector_id="conn-1", channel_id="C123", ts="1620000000.000100"
        )
        assert result is mock_record
        mock_graph.find_slack_burst_record_by_ts.assert_called_once_with(
            "conn-1", "C123", "1620000000.000100", transaction="txn-token"
        )

    @pytest.mark.asyncio
    async def test_returns_none_when_not_found(self):
        from unittest.mock import AsyncMock, MagicMock

        from app.connectors.core.base.data_store.graph_data_store import (
            GraphTransactionStore,
        )

        mock_graph = MagicMock()
        mock_graph.find_slack_burst_record_by_ts = AsyncMock(return_value=None)

        store = GraphTransactionStore.__new__(GraphTransactionStore)
        store.graph_provider = mock_graph
        store.txn = None

        result = await store.find_slack_burst_record_by_ts(
            connector_id="conn-1", channel_id="C123", ts="1.0"
        )
        assert result is None


class TestTransactionRollsBackOnCancellation:
    """A cancelled transaction must roll back, or its session leaks.

    `asyncio.CancelledError` is a BaseException, so `except Exception` let a
    cancellation -- the record-processing timeout, or a lost-lease guard --
    pass through `transaction()` with neither rollback nor commit. The session
    stayed in the Neo4j client's `_active_sessions` holding a pooled
    connection, and nothing sweeps that map until process shutdown. Under
    load each cancel leaked one of the pool's 100 connections until every
    query waited out the 60s acquisition timeout -- producing more record
    timeouts, more cancels, more leaks. Observed live as
    "failed to obtain a connection from the pool within 60s" ~25 minutes
    into every run.
    """

    @pytest.mark.asyncio
    async def test_cancellation_inside_the_transaction_rolls_back(
        self, mock_graph_provider
    ) -> None:
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)

        async def work() -> None:
            async with store.transaction():
                await asyncio.sleep(10)  # cancelled here

        task = asyncio.create_task(work())
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        mock_graph_provider.rollback_transaction.assert_awaited_once_with("txn-123")
        mock_graph_provider.commit_transaction.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failing_rollback_does_not_mask_the_cancellation(
        self, mock_graph_provider
    ) -> None:
        """The client's abort already tolerates a dead session; if it still
        raises, the caller must see the cancellation, not the rollback error."""
        mock_graph_provider.rollback_transaction = AsyncMock(
            side_effect=RuntimeError("session already gone")
        )
        store = GraphDataStore(logging.getLogger("test"), mock_graph_provider)

        async def work() -> None:
            async with store.transaction():
                await asyncio.sleep(10)

        task = asyncio.create_task(work())
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        mock_graph_provider.rollback_transaction.assert_awaited_once()


class TestAUniqueConstraintHitIsNoError:
    """The transaction rolls back as ever, and whoever opened it decides what the hit means."""

    @staticmethod
    def _store() -> tuple[GraphDataStore, MagicMock, MagicMock]:
        provider = MagicMock()
        provider.begin_transaction = AsyncMock(return_value="txn-1")
        provider.commit_transaction = AsyncMock()
        provider.rollback_transaction = AsyncMock()
        provider.is_write_conflict = MagicMock(return_value=False)
        provider.is_transient_error = MagicMock(return_value=False)
        logger = MagicMock()
        return GraphDataStore(logger, provider), provider, logger

    @pytest.mark.asyncio
    async def test_it_rolls_back_and_logs_no_error(self) -> None:
        store, provider, logger = self._store()

        async def taken(tx_store) -> None:
            raise UniqueConstraintViolation("already exists with label `AgentInstances`: 'taken-handle'")

        with pytest.raises(UniqueConstraintViolation):
            await store.execute_in_transaction(taken)

        provider.rollback_transaction.assert_awaited_once()
        provider.commit_transaction.assert_not_awaited()
        logger.error.assert_not_called()
        assert not [c for c in logger.log.call_args_list if c.args[0] >= logging.ERROR]
        assert "taken-handle" not in str(logger.mock_calls)

    @pytest.mark.asyncio
    async def test_any_other_failure_is_still_an_error(self) -> None:
        store, provider, logger = self._store()

        async def broken(tx_store) -> None:
            raise RuntimeError("connection reset")

        with pytest.raises(RuntimeError):
            await store.execute_in_transaction(broken)

        provider.rollback_transaction.assert_awaited_once()
        (call,) = logger.log.call_args_list
        assert call.args[0] == logging.ERROR
        assert_not_logged_mock(logger, "connection reset")  # the kind, never the text


class TestExecuteInTransactionRetriesTransientFailures:
    """Only when the provider says the failed attempt rolled back cleanly."""

    @staticmethod
    def _store(transient: bool) -> tuple[GraphDataStore, MagicMock]:
        provider = MagicMock()
        provider.begin_transaction = AsyncMock(side_effect=[f"txn-{i}" for i in range(10)])
        provider.commit_transaction = AsyncMock()
        provider.rollback_transaction = AsyncMock()
        provider.is_transient_error = MagicMock(return_value=transient)
        return GraphDataStore(MagicMock(), provider), provider

    @pytest.mark.asyncio
    async def test_a_transient_failure_is_retried_after_rollback(self, monkeypatch) -> None:
        store, provider = self._store(transient=True)
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        calls = 0

        async def flaky(tx_store) -> str:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise RuntimeError("DeadlockDetected")
            return "done"

        assert await store.execute_in_transaction(flaky) == "done"
        assert calls == 3
        assert provider.rollback_transaction.await_count == 2
        provider.commit_transaction.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_non_transient_failure_is_not_retried(self) -> None:
        store, provider = self._store(transient=False)
        calls = 0

        async def failing(tx_store) -> None:
            nonlocal calls
            calls += 1
            raise RuntimeError("constraint violation")

        with pytest.raises(RuntimeError, match="constraint"):
            await store.execute_in_transaction(failing)
        assert calls == 1
        provider.rollback_transaction.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_the_retry_budget_is_bounded(self, monkeypatch) -> None:
        store, provider = self._store(transient=True)
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())

        async def always_deadlocks(tx_store) -> None:
            raise RuntimeError("DeadlockDetected")

        with pytest.raises(RuntimeError, match="Deadlock"):
            await store.execute_in_transaction(always_deadlocks)
        assert provider.rollback_transaction.await_count == 6

    @pytest.mark.asyncio
    async def test_a_timeout_is_retried_once_under_the_shorter_limit(self, monkeypatch) -> None:
        store, provider = self._store(transient=False)
        provider.is_transaction_timeout = MagicMock(return_value=True)
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        from app.services.graph_db.common.transaction_timeout import (
            limited_transaction_timeout,
        )

        calls = 0

        async def flaky(tx_store) -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                assert limited_transaction_timeout(120.0) == 120.0
                raise RuntimeError("transaction timed out")
            assert limited_transaction_timeout(120.0) == graph_data_store_module._RETRY_TRANSACTION_TIMEOUT
            return "done"

        assert await store.execute_in_transaction(flaky) == "done"
        assert calls == 2
        assert provider.rollback_transaction.await_count == 1

    @pytest.mark.asyncio
    async def test_a_timeout_does_not_use_the_conflict_budget(self, monkeypatch) -> None:
        store, provider = self._store(transient=False)
        provider.is_transaction_timeout = MagicMock(return_value=True)
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())

        async def always_times_out(tx_store) -> None:
            raise RuntimeError("transaction timed out")

        with pytest.raises(RuntimeError, match="timed out"):
            await store.execute_in_transaction(always_times_out)
        assert provider.rollback_transaction.await_count == 2

    @pytest.mark.asyncio
    async def test_a_commit_whose_outcome_is_unknown_is_not_retried(self, monkeypatch) -> None:
        from app.core.db.errors import DbTimeout

        store, provider = self._store(transient=False)
        provider.is_transaction_timeout = MagicMock(return_value=True)
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())

        @contextlib.asynccontextmanager
        async def commit_timed_out(*, explicit: bool | None = None) -> AsyncIterator[MagicMock]:
            yield MagicMock()
            error = DbTimeout("commit timed out")
            error.commit_outcome_unknown = True  # type: ignore[attr-defined]
            raise error

        monkeypatch.setattr(store, "transaction", commit_timed_out)
        calls = 0

        async def wrote_once(_tx_store: MagicMock) -> None:
            nonlocal calls
            calls += 1

        with pytest.raises(DbTimeout, match="commit timed out"):
            await store.execute_in_transaction(wrote_once)
        assert calls == 1

    @pytest.mark.asyncio
    async def test_a_provider_without_a_timeout_classifier_raises_its_own_error(self) -> None:
        class Bare:
            logger = MagicMock()

            async def begin_transaction(self, *_args: object, **_kwargs: object) -> str:
                return "txn-1"

            async def commit_transaction(self, *_args: object, **_kwargs: object) -> None:
                return None

            async def rollback_transaction(self, *_args: object, **_kwargs: object) -> None:
                return None

            def is_transient_error(self, _error: BaseException, *, explicit: bool | None = None) -> bool:
                return False

            def is_write_conflict(self, _error: BaseException) -> bool:
                return False

            def opens_explicit_transaction(self, explicit: bool | None = None) -> bool:
                return True

        store = GraphDataStore(MagicMock(), Bare())

        async def failing(tx_store: object) -> None:
            raise ConnectionError("graph database unreachable")

        with pytest.raises(ConnectionError, match="unreachable"):
            await store.execute_in_transaction(failing)


# The exception text ArangoDB's HTTP client raised in the 2 October nightly, when an
# SMB sync's on_new_records collided with indexing writing the same record.
ARANGO_BATCH_CONFLICT = "Batch insert failed with 1 error(s): Item 0: [1200] write-write conflict"


class _Processor:
    """Stands in for DataSourceEntitiesProcessor: the decorator reads `data_store_provider`."""

    def __init__(self, data_store_provider: object, failures: list[Exception]) -> None:
        self.data_store_provider = data_store_provider
        self.failures = failures
        self.calls = 0

    @retry_on_deadlock()
    async def on_new_records(self) -> str:
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return "stored"


def _arango_store() -> GraphDataStore:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider

    provider = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    return GraphDataStore(MagicMock(), provider)


class TestRetryOnArangoWriteConflict:
    """ArangoDB reports a clash with another writer as errorNum 1200, never as a deadlock."""

    @pytest.fixture(autouse=True)
    def _no_backoff(self, monkeypatch) -> None:
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())

    @pytest.mark.parametrize(
        "message",
        [
            ARANGO_BATCH_CONFLICT,
            'Query failed (status=409): {"code":409,"error":true,"errorMessage":"write-write conflict","errorNum":1200}',
        ],
    )
    def test_the_arango_store_calls_a_write_conflict_transient(self, message: str) -> None:
        assert _arango_store().is_transient_error(RuntimeError(message)) is True

    def test_the_arango_store_does_not_call_other_failures_transient(self) -> None:
        store = _arango_store()
        assert store.is_transient_error(RuntimeError("unique constraint violated - [1210]")) is False
        assert store.is_transient_error(asyncio.CancelledError()) is False

    @pytest.mark.asyncio
    async def test_a_write_conflict_reruns_the_method(self) -> None:
        processor = _Processor(_arango_store(), [RuntimeError(ARANGO_BATCH_CONFLICT)])
        assert await processor.on_new_records() == "stored"
        assert processor.calls == 2

    @pytest.mark.asyncio
    async def test_a_lasting_write_conflict_still_raises(self) -> None:
        processor = _Processor(_arango_store(), [RuntimeError(ARANGO_BATCH_CONFLICT) for _ in range(10)])
        with pytest.raises(RuntimeError, match=r"\[1200\]"):
            await processor.on_new_records()
        assert processor.calls == 6

    @pytest.mark.asyncio
    async def test_any_other_failure_raises_at_once(self) -> None:
        processor = _Processor(_arango_store(), [RuntimeError("unique constraint violated - [1210]")])
        with pytest.raises(RuntimeError, match="1210"):
            await processor.on_new_records()
        assert processor.calls == 1

    @pytest.mark.asyncio
    async def test_a_mocked_store_is_not_taken_as_saying_retry(self) -> None:
        processor = _Processor(MagicMock(), [RuntimeError(ARANGO_BATCH_CONFLICT)])
        with pytest.raises(RuntimeError, match=r"\[1200\]"):
            await processor.on_new_records()
        assert processor.calls == 1


class TestWriteConflictRetryBudget:
    """A 1200 conflict clears only when the other writer commits, and an indexing
    stream transaction can hold a record for seconds: the retries must outlast that."""

    @pytest.fixture
    def slept(self, monkeypatch) -> list[float]:
        waits: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            waits.append(seconds)

        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", fake_sleep)
        return waits

    @staticmethod
    def _pin_jitter(monkeypatch, pick) -> None:
        monkeypatch.setattr(random, "uniform", pick)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("pick", "waits"),
        [
            (lambda low, high: (low + high) / 2, [0.5, 1.0, 2.0, 4.0, 4.0]),
            (lambda low, high: low, [0.4, 0.8, 1.6, 3.2, 3.2]),
            (lambda low, high: high, [0.6, 1.2, 2.4, 4.8, 4.8]),
        ],
        ids=["nominal", "shortest", "longest"],
    )
    async def test_the_schedule_spans_seconds_and_stays_bounded(self, slept, monkeypatch, pick, waits) -> None:
        self._pin_jitter(monkeypatch, pick)
        processor = _Processor(_arango_store(), [RuntimeError(ARANGO_BATCH_CONFLICT) for _ in range(10)])
        with pytest.raises(RuntimeError, match=r"\[1200\]"):
            await processor.on_new_records()
        assert processor.calls == 6
        assert slept == pytest.approx(waits)

    @staticmethod
    def _conflict_until(slept: list[float], seconds: float) -> Callable[[], None]:
        def raise_while_held() -> None:
            if sum(slept) < seconds:
                raise RuntimeError(ARANGO_BATCH_CONFLICT)
        return raise_while_held

    @pytest.mark.asyncio
    async def test_the_decorator_outlasts_a_five_second_conflict(self, slept, monkeypatch) -> None:
        self._pin_jitter(monkeypatch, lambda low, high: low)
        held = self._conflict_until(slept, 5.0)

        class Indexing(_Processor):
            @retry_on_deadlock()
            async def on_new_records(self) -> str:
                self.calls += 1
                held()
                return "stored"

        processor = Indexing(_arango_store(), [])
        assert await processor.on_new_records() == "stored"
        assert processor.calls == 5

    @pytest.mark.asyncio
    async def test_execute_in_transaction_outlasts_a_five_second_conflict(self, slept, monkeypatch) -> None:
        self._pin_jitter(monkeypatch, lambda low, high: low)
        held = self._conflict_until(slept, 5.0)
        provider = MagicMock()
        provider.begin_transaction = AsyncMock(side_effect=[f"txn-{i}" for i in range(10)])
        provider.commit_transaction = AsyncMock()
        provider.rollback_transaction = AsyncMock()
        provider.is_transient_error = MagicMock(return_value=True)
        store = GraphDataStore(MagicMock(), provider)

        async def write(tx_store) -> str:
            held()
            return "done"

        assert await store.execute_in_transaction(write) == "done"
        assert provider.rollback_transaction.await_count == 4
        provider.commit_transaction.assert_awaited_once()


class TestExecuteIdempotentInTransactionRetriesConflicts:
    """KG-32: an idempotent block is re-run on any write conflict, including
    where the failed attempt may have partly landed (Neo4j auto-commit)."""

    @staticmethod
    def _store(conflict: bool) -> tuple[GraphDataStore, MagicMock]:
        provider = MagicMock()
        provider.begin_transaction = AsyncMock(side_effect=[f"txn-{i}" for i in range(10)])
        provider.commit_transaction = AsyncMock()
        provider.rollback_transaction = AsyncMock()
        provider.is_transient_error = MagicMock(return_value=False)
        provider.is_write_conflict = MagicMock(return_value=conflict)
        return GraphDataStore(MagicMock(), provider), provider

    @pytest.mark.asyncio
    async def test_a_conflict_is_retried_from_the_start(self, monkeypatch) -> None:
        store, provider = self._store(conflict=True)
        sleep = AsyncMock()
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", sleep)
        calls = 0

        async def flaky(tx_store, value: str) -> str:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise RuntimeError("[1200] write-write conflict")
            return value

        assert await store.execute_idempotent_in_transaction(flaky, "done") == "done"
        assert calls == 3
        assert provider.rollback_transaction.await_count == 2
        provider.commit_transaction.assert_awaited_once()
        assert sleep.await_count == 2

    @pytest.mark.asyncio
    async def test_other_failures_are_not_retried(self) -> None:
        store, provider = self._store(conflict=False)

        async def failing(tx_store) -> None:
            raise RuntimeError("record not found")

        with pytest.raises(RuntimeError, match="not found"):
            await store.execute_idempotent_in_transaction(failing)
        provider.rollback_transaction.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_retries_follow_the_shared_bounded_schedule(self, monkeypatch) -> None:
        store, provider = self._store(conflict=True)
        sleep = AsyncMock()
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", sleep)

        async def always_conflicts(tx_store) -> None:
            raise RuntimeError("DeadlockDetected")

        with pytest.raises(RuntimeError, match="Deadlock"):
            await store.execute_idempotent_in_transaction(always_conflicts)
        from app.connectors.core.base.data_store import graph_data_store as module

        assert provider.rollback_transaction.await_count == module._RETRY_ATTEMPTS
        delays = [c.args[0] for c in sleep.await_args_list]
        assert len(delays) == module._RETRY_ATTEMPTS - 1
        assert all(0 < d <= module._RETRY_MAX_DELAY * (1 + module._RETRY_JITTER) for d in delays)

    @pytest.mark.asyncio
    async def test_a_timeout_is_retried_once_not_as_a_conflict(self, monkeypatch) -> None:
        store, provider = self._store(conflict=False)
        provider.is_transaction_timeout = MagicMock(return_value=True)
        monkeypatch.setattr("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", AsyncMock())
        calls = 0

        async def flaky(tx_store) -> str:
            nonlocal calls
            calls += 1
            if calls < 3:
                raise RuntimeError("transaction timed out")
            return "done"

        with pytest.raises(RuntimeError, match="timed out"):
            await store.execute_idempotent_in_transaction(flaky)
        assert calls == 2
        assert provider.rollback_transaction.await_count == 2
