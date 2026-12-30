"""Tests for DataStore abstract classes: DataStoreProvider, BaseDataStore, TransactionStore."""

import logging
from typing import AsyncContextManager
from unittest.mock import MagicMock

import pytest

from app.connectors.core.base.data_store.data_store import (
    BaseDataStore,
    DataStoreProvider,
    TransactionStore,
)


# ------------------------------------------------------------------ #
# Concrete implementations for testing abstract classes
# ------------------------------------------------------------------ #

class ConcreteDataStoreProvider(DataStoreProvider):
    """Minimal concrete implementation of DataStoreProvider for testing."""

    def __init__(self, logger):
        super().__init__(logger)
        self._mock_tx = MagicMock()

    async def transaction(self, explicit: bool | None = None) -> AsyncContextManager["TransactionStore"]:
        return self._mock_tx

    async def execute_in_transaction(self, func, *args, **kwargs) -> None:
        return await func(*args, **kwargs)

    async def compare_and_set_indexing_status(
        self, record_ids: list, expected: str, new_status: str
    ) -> list:
        return list(record_ids)

    async def get_existing_record_keys(self, record_ids: list) -> set:
        return set(record_ids)


class ConcreteTransactionStore(TransactionStore):
    """Minimal concrete implementation of TransactionStore for testing."""

    def __init__(self):
        self._records = {}
        self._committed = False
        self._rolled_back = False

    async def commit(self):
        self._committed = True

    async def rollback(self):
        self._rolled_back = True

    async def get_record_by_key(self, key, *, raise_on_error=False):
        return self._records.get(key)

    async def get_record_by_external_id(self, connector_id, external_id, visibility=None, *, raise_on_error=False):
        return None

    async def take_back_kept_record_group(self, group_id) -> bool:
        return True

    async def get_record_by_external_revision_id(self, connector_id, external_revision_id):
        return None

    async def get_record_by_issue_key(self, connector_id, issue_key):
        return None

    async def get_records_by_parent(self, connector_id, parent_external_record_id, record_type=None, *, visibility=None):
        return []

    async def get_records_by_record_type(self, connector_id, record_type):
        return []

    async def get_record_path(self, record_id):
        return None

    async def get_record_path_segments(self, record_id):
        return []

    async def get_records_by_status(
        self, org_id, connector_id, status_filters, limit=None, record_group_id=None, is_placeholder=None,
        after_key=None, exclude_statuses=None, visibility=None,
    ):
        return []

    async def get_record_group_by_external_id(self, connector_id, external_id):
        return None

    async def create_record_groups_relation(self, child_id, parent_id):
        pass

    async def create_user_group_membership(self, user_source_id, group_external_id, connector_id):
        return True

    async def get_user_by_email(self, email, *, raise_on_error=False, org_id=None):
        return None

    async def get_users_by_emails(self, emails, *, raise_on_error=False, org_id=None) -> dict:
        return {}

    async def get_user_by_source_id(self, source_user_id, connector_id, *, raise_on_error=False):
        return None

    async def get_app_user_by_email(self, email, connector_id):
        return None

    async def batch_upsert_people(self, people):
        pass

    async def get_person_by_email(self, email, org_id, *, raise_on_error=False):
        return None

    async def upsert_person_by_email(self, person, *, raise_on_error=False):
        return None

    async def upsert_person_by_source_key(self, person, *, raise_on_error: bool = False) -> None:
        return None

    async def get_person_by_source_key(self, source_key, org_id) -> None:
        return None

    async def ensure_app_membership(
        self, principal_id, principal_collection, connector_id, *,
        is_external, source_user_id=None,
    ):
        pass

    async def reap_stale_external_app_relations(self, connector_id):
        return 0

    async def get_users(self, org_id, active=True, *, raise_on_error=False):
        return []

    async def get_user_groups(self, connector_id, org_id, *, raise_on_error=False):
        return []

    async def delete_record_by_key(self, key):
        self._records.pop(key, None)

    async def delete_record_by_external_id(self, connector_id, external_id, user_id=None, *, soft_delete=False):
        pass

    async def get_record_by_conversation_index(self, connector_id, conversation_index, thread_id, org_id, user_id):
        return None

    async def remove_user_access_to_record(self, connector_id, external_id, user_id):
        pass

    async def delete_user_group_by_id(self, group_id):
        pass

    async def get_record_owner_source_user_email(self, record_id, *, raise_on_error=False):
        return None

    async def batch_upsert_records(self, records, *, release_trashed_external_ids=False):
        pass

    async def lock_stored_records(self, records, org_id, *, also=()) -> None:
        pass

    async def batch_upsert_record_groups(self, record_groups):
        pass

    async def batch_upsert_record_permissions(self, record_id, permissions):
        pass

    async def batch_upsert_record_group_permissions(self, record_group_id, permissions, connector_id, org_id):
        pass

    async def batch_upsert_user_groups(self, user_groups):
        pass

    async def batch_upsert_app_users(self, users, org_id):
        pass

    async def batch_upsert_orgs(self, orgs):
        pass

    async def create_record_relation(self, from_record_id, to_record_id, relation_type):
        pass

    async def create_record_group_relation(self, record_id, record_group_id):
        pass

    async def create_sync_point(self, sync_point_key, sync_point_data):
        pass

    async def delete_sync_point(self, sync_point_key):
        pass

    async def read_sync_point(self, sync_point_key, *, raise_on_error=False):
        pass

    async def update_sync_point(self, sync_point_key, sync_point_data):
        pass

    async def get_edges_from_node(self, from_node_id, edge_collection, *, raise_on_error=False):
        return []
    
    async def get_edges_from_node_with_target_name(self, from_node_id, edge_collection, *, raise_on_error=False):
        return []

    async def get_edge(self, from_id, from_collection, to_id, to_collection, collection, *, raise_on_error=False):
        return None

    async def delete_edge(self, from_id, from_collection, to_id, to_collection, collection):
        pass

    async def delete_edges_by_relationship_types(self, from_id, from_collection, collection, relationship_types, *,
                                                 raise_on_error=False, keep_address_matched=False):
        return 0

    async def delete_parent_child_edge_to_record(self, record_id):
        return 0

    async def ensure_team_app_edge(self, connector_id: str, org_id: str) -> None:
        pass

    async def upsert_authenticated_as(self, creator_key, source_user_key, connector_id, org_id, *, target_collection="users") -> None:
        pass

    async def remove_authenticated_as(self, connector_id) -> None:
        pass

    async def set_directory_link(self, user_key, connector_id, email, org_id) -> None:
        pass

    async def find_slack_burst_record_by_ts(self, connector_id, channel_id, ts):
        return None

    async def get_slack_message_records_in_span(self, connector_id, external_group_id, start_ms, end_ms) -> list:
        return []

    async def get_user_by_user_id(self, user_id, *, raise_on_error=False, org_id=None) -> None:
        return None

    async def get_user_group_by_external_id(self, connector_id, external_id, *, raise_on_error=False):
        return None

    async def get_app_role_by_external_id(self, connector_id, external_id, *, raise_on_error=False):
        return None

    async def get_app_by_id(self, connector_id, *, raise_on_error=False) -> None:
        return None

    async def get_app_users(self, org_id, connector_id, *, raise_on_error=False):
        return []

    async def get_file_record_by_id(self, id):
        return None

    async def get_first_user_with_permission_to_node(self, node_id, node_collection):
        return None

    async def get_existing_keys(self, collection: str, keys: list[str]) -> set[str]:
        return set()

    async def delete_access_edges_of_missing_records(self, record_ids: list[str]) -> int:
        return 0

    async def batch_create_edges(self, edges, collection):
        pass

    async def create_edges_if_absent(self, edges: list[dict], collection: str) -> None:
        pass

    async def delete_edges_between_collections(self, from_id, from_collection, edge_collection, to_collection):
        pass

    async def delete_record_entity_relations(self, record_id, to_collection, origin) -> int:
        return 0

    async def replace_record_entity_relations(
        self, record_id, to_collections, origin, edges, *, keep_edge_types=(),
    ) -> None:
        pass

    async def get_record_by_weburl(self, weburl, org_id=None):
        return None

    async def get_org_apps(self, org_id) -> list:
        return []

    async def get_records_by_weburls(self, weburls, org_id) -> list:
        return []

    async def get_issue_sites(self, org_id, connector_names) -> list:
        return []

    async def get_records_linking_to_weburls(self, weburls, org_id, connector_names, limit=100, after=None) -> list:
        return []

    async def replace_record_refs(self, org_id, rows, token, now_ms) -> list:
        return []

    async def attach_link_keys(self, org_id, rows, token, now_ms) -> dict:
        return {"keys": [], "holders": []}

    async def delete_records_and_relations(self, record_key, hard_delete=False):
        pass

    async def get_app_creator_user(self, connector_id):
        return None


class TestDataStoreProvider:
    """Tests for DataStoreProvider base class."""

    def test_init_stores_logger(self):
        logger = logging.getLogger("test")
        provider = ConcreteDataStoreProvider(logger)
        assert provider.logger is logger

    @pytest.mark.asyncio
    async def test_execute_in_transaction(self):
        logger = logging.getLogger("test")
        provider = ConcreteDataStoreProvider(logger)

        async def my_func(x, y):
            return x + y

        result = await provider.execute_in_transaction(my_func, 3, 5)
        assert result == 8


class TestTransactionStore:
    """Tests for the TransactionStore concrete implementation."""

    @pytest.mark.asyncio
    async def test_commit(self):
        store = ConcreteTransactionStore()
        await store.commit()
        assert store._committed is True

    def test_a_store_that_does_not_say_is_never_transient(self) -> None:
        assert ConcreteTransactionStore().is_transient_error(RuntimeError("x")) is False

    @pytest.mark.asyncio
    async def test_rollback(self):
        store = ConcreteTransactionStore()
        await store.rollback()
        assert store._rolled_back is True

    @pytest.mark.asyncio
    async def test_get_record_by_key_found(self):
        store = ConcreteTransactionStore()
        store._records["rec1"] = {"name": "Record 1"}
        result = await store.get_record_by_key("rec1")
        assert result == {"name": "Record 1"}

    @pytest.mark.asyncio
    async def test_get_record_by_key_not_found(self):
        store = ConcreteTransactionStore()
        result = await store.get_record_by_key("missing")
        assert result is None

    @pytest.mark.asyncio
    async def test_delete_record_by_key(self):
        store = ConcreteTransactionStore()
        store._records["rec1"] = {"name": "Record 1"}
        await store.delete_record_by_key("rec1")
        assert "rec1" not in store._records

    @pytest.mark.asyncio
    async def test_get_record_by_external_id_returns_none(self):
        store = ConcreteTransactionStore()
        result = await store.get_record_by_external_id("conn1", "ext1")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_record_by_external_revision_id_returns_none(self):
        store = ConcreteTransactionStore()
        result = await store.get_record_by_external_revision_id("conn1", "rev1")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_records_by_status_returns_empty(self):
        store = ConcreteTransactionStore()
        result = await store.get_records_by_status("org1", "conn1", ["active"])
        assert result == []

    @pytest.mark.asyncio
    async def test_get_users_returns_empty(self):
        store = ConcreteTransactionStore()
        result = await store.get_users("org1")
        assert result == []

    @pytest.mark.asyncio
    async def test_get_user_by_email_returns_none(self):
        store = ConcreteTransactionStore()
        result = await store.get_user_by_email("test@example.com")
        assert result is None

    @pytest.mark.asyncio
    async def test_create_user_group_membership(self):
        store = ConcreteTransactionStore()
        result = await store.create_user_group_membership("user1", "group1", "conn1")
        assert result is True

    @pytest.mark.asyncio
    async def test_get_edges_from_node_returns_empty(self):
        store = ConcreteTransactionStore()
        result = await store.get_edges_from_node("node1", "edge_coll")
        assert result == []

    @pytest.mark.asyncio
    async def test_get_edges_from_node_with_target_name_returns_empty(self):
        store = ConcreteTransactionStore()
        result = await store.get_edges_from_node_with_target_name("node1", "edge_coll")
        assert result == []

    @pytest.mark.asyncio
    async def test_get_edge_returns_none(self):
        store = ConcreteTransactionStore()
        result = await store.get_edge("from1", "from_coll", "to1", "to_coll", "edge_coll")
        assert result is None

    @pytest.mark.asyncio
    async def test_delete_edges_by_relationship_types_returns_zero(self):
        store = ConcreteTransactionStore()
        result = await store.delete_edges_by_relationship_types("from1", "from_coll", "edge_coll", ["TYPE_A"])
        assert result == 0

    @pytest.mark.asyncio
    async def test_delete_parent_child_edge_to_record_returns_zero(self):
        store = ConcreteTransactionStore()
        result = await store.delete_parent_child_edge_to_record("rec1")
        assert result == 0


class TestDataStoreProviderTransaction:
    """Tests for DataStoreProvider.transaction() method."""

    @pytest.mark.asyncio
    async def test_transaction_returns_context_manager(self):
        logger = logging.getLogger("test")
        provider = ConcreteDataStoreProvider(logger)
        result = await provider.transaction()
        assert result is provider._mock_tx

    @pytest.mark.asyncio
    async def test_execute_in_transaction_with_kwargs(self):
        logger = logging.getLogger("test")
        provider = ConcreteDataStoreProvider(logger)

        async def my_func(x, y=10):
            return x + y

        result = await provider.execute_in_transaction(my_func, 5, y=20)
        assert result == 25


class TestBaseDataStoreCannotBeInstantiated:
    """Verify that BaseDataStore and DataStoreProvider cannot be instantiated directly."""

    def test_base_data_store_is_abstract(self):
        with pytest.raises(TypeError):
            BaseDataStore()

    def test_data_store_provider_is_abstract(self):
        with pytest.raises(TypeError):
            DataStoreProvider(logging.getLogger("test"))

    def test_transaction_store_is_abstract(self):
        with pytest.raises(TypeError):
            TransactionStore()


# ============================================================================
# Slack diff: find_slack_burst_record_by_ts abstract method on BaseDataStore
# ============================================================================

class TestBaseDataStoreFindSlackBurstRecord:
    def test_abstract_method_exists(self):
        assert hasattr(BaseDataStore, "find_slack_burst_record_by_ts")
        method = getattr(BaseDataStore, "find_slack_burst_record_by_ts")
        assert getattr(method, "__isabstractmethod__", False) is True


class TestLookupContractMatchesTheCreatePath:
    """on_new_user_groups and on_new_app_roles call these on a TransactionStore
    with raise_on_error=True. The abstract signatures have to accept it, or a
    store that implements the ABC as declared raises TypeError on the create
    path instead of refusing the duplicate write.

    Checked at runtime because pyright cannot: DataStoreProvider.transaction()
    is annotated as an async def returning AsyncContextManager, so
    `async with ...transaction() as tx_store` types tx_store as Unknown and
    every call on it goes unchecked.
    """

    @pytest.mark.parametrize(
        "method", ["get_user_group_by_external_id", "get_app_role_by_external_id"]
    )
    def test_the_abstract_lookup_takes_raise_on_error_as_a_keyword(self, method):
        import inspect

        from app.connectors.core.base.data_store.data_store import BaseDataStore

        params = inspect.signature(getattr(BaseDataStore, method)).parameters
        assert "raise_on_error" in params, f"BaseDataStore.{method} does not accept raise_on_error"
        assert params["raise_on_error"].kind is inspect.Parameter.KEYWORD_ONLY
        assert params["raise_on_error"].default is False
