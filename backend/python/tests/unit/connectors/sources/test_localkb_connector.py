"""Tests for the LocalKB connector, KB service, Knowledge Hub service, and migration service."""

import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import (
    CollectionNames,
    Connectors,
    OriginTypes,
)
from app.connectors.sources.localKB.connector import (
    KB_CONNECTOR_NAME,
    KBApp,
    KnowledgeBaseConnector,
)
from app.connectors.sources.localKB.handlers.kb_service import (
    KnowledgeBaseService,
)
from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.core.org_context import for_org
from app.models.entities import FileRecord, RecordType
from fastapi import HTTPException


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[None]:
    # As in a request: the knowledge-base service reads users in the org the request is bound to.
    with for_org("org1", job="unit"):
        yield


def _make_connector():
    """Build a KnowledgeBaseConnector with all dependencies mocked."""
    logger = MagicMock()
    data_entities_processor = MagicMock()
    data_entities_processor.org_id = "org-1"
    data_entities_processor.reindex_existing_records = AsyncMock()
    data_store_provider = MagicMock()
    config_service = AsyncMock()
    connector_id = "kb-conn-1"
    connector = KnowledgeBaseConnector(
        logger=logger,
        data_entities_processor=data_entities_processor,
        data_store_provider=data_store_provider,
        config_service=config_service,
        connector_id=connector_id,
        scope="team",
        created_by="test-user",
    )
    return connector


def _make_kb_service():
    """Build a KnowledgeBaseService with mocked dependencies."""
    logger = MagicMock()
    graph_provider = AsyncMock()
    # Synchronous like the real providers; an AsyncMock's coroutine would read as a yes.
    graph_provider.is_write_conflict = MagicMock(return_value=False)
    kafka_service = MagicMock()
    processor = AsyncMock()
    processor.on_new_records = AsyncMock()
    processor.on_record_metadata_update = AsyncMock()
    processor.on_records_deleted_cascade = AsyncMock(return_value={"success": True, "virtual_record_ids": []})
    return KnowledgeBaseService(
        logger=logger,
        graph_provider=graph_provider,
        kafka_service=kafka_service,
        processor_for_kb=AsyncMock(return_value=processor),
        # A delete records its entity cleanup intent here first.
        config_service=AsyncMock(),
    )


def _make_knowledge_hub_service():
    """Build a KnowledgeHubService with mocked dependencies."""
    logger = MagicMock()
    graph_provider = AsyncMock()
    return KnowledgeHubService(logger=logger, graph_provider=graph_provider)


def _make_record(**overrides):
    """Build a minimal Record for testing the connector."""
    defaults = {
        "org_id": "org-1",
        "external_record_id": "ext-file-1",
        "record_name": "test.pdf",
        "origin": OriginTypes.UPLOAD,
        "connector_name": Connectors.KNOWLEDGE_BASE,
        "connector_id": "kb-conn-1",
        "record_type": RecordType.FILE,
        "version": 1,
        "mime_type": "application/pdf",
        "source_created_at": 1000,
        "source_updated_at": 2000,
        "is_file": True,
        "extension": "pdf",
        "size_in_bytes": 500,
        "weburl": "https://example.com/file.pdf",
    }
    defaults.update(overrides)
    return FileRecord(**defaults)


# ===================================================================
# KBApp tests
# ===================================================================

class TestKBApp:
    def test_app_initialization(self):
        app = KBApp("conn-1")
        assert app.app_name == Connectors.KNOWLEDGE_BASE

    def test_connector_name_constant(self):
        assert KB_CONNECTOR_NAME == "Collections"


# ===================================================================
# KnowledgeBaseConnector tests
# ===================================================================

class TestKnowledgeBaseConnector:
    @pytest.mark.asyncio
    async def test_init_returns_true(self):
        connector = _make_connector()
        result = await connector.init()
        assert result is True

    @pytest.mark.asyncio
    async def test_test_connection_and_access_always_true(self):
        connector = _make_connector()
        result = await connector.test_connection_and_access()
        assert result is True

    @pytest.mark.asyncio
    async def test_run_sync_is_noop(self):
        connector = _make_connector()
        result = await connector.run_sync()
        assert result is None

    @pytest.mark.asyncio
    async def test_run_incremental_sync_is_noop(self):
        connector = _make_connector()
        result = await connector.run_incremental_sync()
        assert result is None

    def test_handle_webhook_is_noop(self):
        connector = _make_connector()
        connector.handle_webhook_notification({"type": "test"})

    @pytest.mark.asyncio
    async def test_cleanup(self):
        connector = _make_connector()
        await connector.cleanup()
        connector.logger.info.assert_called()

    @pytest.mark.asyncio
    async def test_reindex_records(self):
        connector = _make_connector()
        records = [_make_record()]
        await connector.reindex_records(records)
        connector.logger.debug.assert_called()
        connector.data_entities_processor.reindex_existing_records.assert_awaited_once_with(records)

    @pytest.mark.asyncio
    async def test_reindex_records_excludes_folder_mime_type(self):
        connector = _make_connector()
        records = [
            _make_record(external_record_id="file-1", mime_type="application/pdf"),
            _make_record(external_record_id="folder-1", mime_type="application/vnd.folder"),
        ]

        await connector.reindex_records(records)

        connector.data_entities_processor.reindex_existing_records.assert_awaited_once()
        filtered_records = connector.data_entities_processor.reindex_existing_records.await_args.args[0]
        assert len(filtered_records) == 1
        assert filtered_records[0].external_record_id == "file-1"

    @pytest.mark.asyncio
    async def test_get_filter_options_returns_empty(self):
        connector = _make_connector()
        result = await connector.get_filter_options("any_key")
        assert result.options == []
        assert result.has_more is False

    @pytest.mark.asyncio
    async def test_get_signed_url_non_upload_origin_returns_none(self):
        connector = _make_connector()
        record = _make_record(origin=OriginTypes.CONNECTOR)
        result = await connector.get_signed_url(record)
        assert result is None

    @pytest.mark.asyncio
    async def test_get_signed_url_no_external_record_id_returns_none(self):
        connector = _make_connector()
        record = _make_record(external_record_id="")
        result = await connector.get_signed_url(record)
        assert result is None

    @pytest.mark.asyncio
    async def test_stream_record_non_upload_raises(self):
        connector = _make_connector()
        record = _make_record(origin=OriginTypes.CONNECTOR)
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(record)
        assert exc_info.value.status_code == 400

    @pytest.mark.asyncio
    async def test_stream_record_no_external_id_raises(self):
        connector = _make_connector()
        record = _make_record(external_record_id="")
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as exc_info:
            await connector.stream_record(record)
        assert exc_info.value.status_code == 404

    @pytest.mark.asyncio
    async def test_create_connector_factory_method(self):
        logger = MagicMock()
        data_store_provider = MagicMock()
        config_service = AsyncMock()
        processor = MagicMock()
        processor.org_id = "org-1"
        connector = await KnowledgeBaseConnector.create_connector(
            logger=logger,
            data_store_provider=data_store_provider,
            config_service=config_service,
            connector_id="kb-conn-1",
            scope="team",
            created_by="user-1",
            data_entities_processor=processor,
        )
        assert isinstance(connector, KnowledgeBaseConnector)


# ===================================================================
# KnowledgeBaseService tests
# ===================================================================

class TestKnowledgeBaseService:
    @pytest.mark.asyncio
    async def test_create_kb_success(self):
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key-1", "fullName": "Test User"}
        )
        svc.graph_provider.begin_transaction = AsyncMock(return_value="txn-1")
        svc.graph_provider.batch_upsert_nodes = AsyncMock()
        svc.graph_provider.batch_create_edges = AsyncMock()
        svc.graph_provider.commit_transaction = AsyncMock()

        result = await svc.create_knowledge_base("user-1", "org-1", "My KB")
        assert result["success"] is True
        assert result["name"] == "My KB"
        assert "id" in result

    @pytest.mark.asyncio
    async def test_create_kb_user_not_found(self):
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await svc.create_knowledge_base("user-1", "org-1", "My KB")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_create_kb_transaction_failure(self):
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key-1", "fullName": "Test User"}
        )
        svc.graph_provider.begin_transaction = AsyncMock(side_effect=Exception("DB down"))

        result = await svc.create_knowledge_base("user-1", "org-1", "My KB")
        assert result["success"] is False
        assert result["code"] == 500

    @pytest.mark.asyncio
    async def test_get_kb_success(self):
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key-1", "_key": "user-key-1"}
        )
        svc.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        svc.graph_provider.get_knowledge_base = AsyncMock(
            return_value={"id": "kb-1", "name": "Test KB"}
        )

        result = await svc.get_knowledge_base("kb-1", "user-1")
        assert result["id"] == "kb-1"

    @pytest.mark.asyncio
    async def test_get_kb_no_permission(self):
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key-1", "_key": "user-key-1"}
        )
        svc.graph_provider.get_user_kb_permission = AsyncMock(return_value=None)

        result = await svc.get_knowledge_base("kb-1", "user-1")
        assert result["success"] is False
        assert result["code"] == 404

    @pytest.mark.asyncio
    async def test_list_user_knowledge_bases(self):
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key-1", "_key": "user-key-1"}
        )
        svc.graph_provider.list_user_knowledge_bases = AsyncMock(
            return_value=(
                [{"id": "kb-1", "name": "KB1"}],
                1,
                {"permissions": ["OWNER", "WRITER"]},
            )
        )

        result = await svc.list_user_knowledge_bases("user-1", "org-1")
        assert "knowledgeBases" in result
        assert result["pagination"]["totalCount"] == 1

    @pytest.mark.asyncio
    async def test_update_kb_insufficient_permission(self):
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key-1"}
        )
        svc.graph_provider.get_user_kb_permission = AsyncMock(return_value="READER")

        result = await svc.update_knowledge_base("kb-1", "user-1", {"groupName": "New"})
        assert result["success"] is False
        assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_delete_kb_owner_only(self):
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key-1", "fullName": "Test"}
        )
        svc.graph_provider.get_user_kb_permission = AsyncMock(return_value="WRITER")

        result = await svc.delete_knowledge_base("kb-1", "user-1", "org-1")
        assert result["success"] is False
        assert result["code"] == 403

    @pytest.mark.asyncio
    async def test_delete_kb_success(self):
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key-1", "fullName": "Test User"}
        )
        svc.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        svc.graph_provider.delete_connector_instance = AsyncMock(
            return_value={"success": True, "virtual_record_ids": []}
        )

        result = await svc.delete_knowledge_base("kb-1", "user-1", "org-1")
        assert result["success"] is True
        assert result["code"] == 200

    @pytest.mark.asyncio
    async def test_delete_kb_names_who_could_open_it_read_before_the_delete(self) -> None:
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "user-key-1"})
        svc.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        order: list[str] = []
        svc.graph_provider.list_kb_permissions = AsyncMock(side_effect=lambda _kb: order.append("read") or [
            {"id": "u-key-2", "type": "USER", "userId": "user-2"},
            {"id": "team-1", "type": "TEAM", "userId": None},
            {"id": "u-key-3", "type": "USER", "userId": None},
        ])
        svc.graph_provider.get_document = AsyncMock(return_value={"name": "Docs"})
        svc.graph_provider.delete_connector_instance = AsyncMock(
            side_effect=lambda *a, **k: order.append("delete") or {"success": True, "virtual_record_ids": []}
        )

        result = await svc.delete_knowledge_base("kb-1", "user-1", "org-1")

        assert result["success"] is True
        assert (result["notifyUsers"], result["notifyTeams"], result["name"]) == (["user-2"], ["team-1"], "Docs")
        assert order == ["read", "delete"]

    @pytest.mark.asyncio
    async def test_delete_kb_still_deletes_when_the_audience_cannot_be_read(self) -> None:
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "user-key-1"})
        svc.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        svc.graph_provider.list_kb_permissions = AsyncMock(side_effect=RuntimeError("store down"))
        svc.graph_provider.delete_connector_instance = AsyncMock(
            return_value={"success": True, "virtual_record_ids": []}
        )

        result = await svc.delete_knowledge_base("kb-1", "user-1", "org-1")

        assert result["success"] is True
        assert "notifyUsers" not in result

    @pytest.mark.asyncio
    async def test_a_new_kb_is_given_its_queue_lane_as_a_knowledge_base(self) -> None:
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key-1", "fullName": "Test User"}
        )
        svc.graph_provider.begin_transaction = AsyncMock(return_value="txn-1")
        svc.graph_provider.batch_upsert_nodes = AsyncMock()
        svc.graph_provider.batch_create_edges = AsyncMock()
        svc.graph_provider.commit_transaction = AsyncMock()
        with patch(
            "app.connectors.sources.localKB.handlers.kb_service.assign_lane_to_new_connector",
            new_callable=AsyncMock,
        ) as assign:
            result = await svc.create_knowledge_base("user-1", "org-1", "My KB")

        assign.assert_awaited_once()
        assert assign.await_args.args[1] == result["id"]
        assert assign.await_args.kwargs == {
            "connector_type": "KB", "scope": "personal", "org_id": "org-1",
        }

    @pytest.mark.asyncio
    async def test_a_create_retried_after_a_write_conflict_gives_the_kb_one_lane_after_the_commit(self) -> None:
        """The writes run under a retry (one user's creates collide on the user
        node); the lane assignment runs once, after the commit that stuck."""
        deadlock = RuntimeError("Neo.TransientError.Transaction.DeadlockDetected")
        svc = _make_kb_service()
        provider = svc.graph_provider
        provider.is_write_conflict = MagicMock(side_effect=lambda e: e is deadlock)
        provider.get_user_by_user_id = AsyncMock(return_value={"id": "user-key-1", "fullName": "Test User"})
        provider.begin_transaction = AsyncMock(side_effect=["txn1", "txn2"])
        provider.batch_upsert_nodes = AsyncMock(return_value=True)
        provider.batch_create_edges = AsyncMock(side_effect=[deadlock, True, True, True])
        provider.commit_transaction = AsyncMock()
        provider.rollback_transaction = AsyncMock()
        commits_when_assigned: list[int] = []

        async def note_commits(*_args: object, **_kwargs: object) -> None:
            commits_when_assigned.append(provider.commit_transaction.await_count)

        with patch("app.connectors.core.base.data_store.graph_data_store.asyncio.sleep", new=AsyncMock()), patch(
            "app.connectors.sources.localKB.handlers.kb_service.assign_lane_to_new_connector",
            side_effect=note_commits,
        ) as assign:
            result = await svc.create_knowledge_base("user-1", "org-1", "My KB")

        assert result["success"] is True
        provider.rollback_transaction.assert_awaited_once_with("txn1")
        provider.commit_transaction.assert_awaited_once_with("txn2")
        assign.assert_awaited_once()
        assert assign.await_args.args[1] == result["id"]
        assert commits_when_assigned == [1], "assigned once, after the commit"

    @pytest.mark.asyncio
    async def test_a_kb_that_failed_to_commit_is_given_no_lane(self) -> None:
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key-1", "fullName": "Test User"}
        )
        svc.graph_provider.begin_transaction = AsyncMock(return_value="txn-1")
        svc.graph_provider.batch_upsert_nodes = AsyncMock()
        svc.graph_provider.batch_create_edges = AsyncMock()
        svc.graph_provider.commit_transaction = AsyncMock(side_effect=RuntimeError("commit failed"))
        with patch(
            "app.connectors.sources.localKB.handlers.kb_service.assign_lane_to_new_connector",
            new_callable=AsyncMock,
        ) as assign:
            result = await svc.create_knowledge_base("user-1", "org-1", "My KB")

        assert result["success"] is False
        assign.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_deleted_kb_frees_its_queue_lane_after_its_cleanup_events(self) -> None:
        svc = _make_kb_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(
            return_value={"id": "user-key-1", "fullName": "Test User"}
        )
        svc.graph_provider.get_user_kb_permission = AsyncMock(return_value="OWNER")
        svc.graph_provider.delete_connector_instance = AsyncMock(
            return_value={"success": True, "virtual_record_ids": []}
        )
        order: list[str] = []
        svc._publish_with_retry = AsyncMock(side_effect=lambda event, _kb: order.append(event["eventType"]))

        async def freed(_logger, kb_id) -> None:
            order.append(f"free:{kb_id}")

        with patch(
            "app.connectors.sources.localKB.handlers.kb_service.free_lane_of_deleted_connector",
            side_effect=freed,
        ):
            result = await svc.delete_knowledge_base("kb-1", "user-1", "org-1")

        assert result["success"] is True
        assert order[-1] == "free:kb-1"
        assert len(order) > 1, "the cleanup events go out first"

    @pytest.mark.asyncio
    async def test_create_folder_in_kb_success(self):
        svc = _make_kb_service()
        svc.graph_provider._validate_folder_creation = AsyncMock(
            return_value={"valid": True}
        )
        svc.graph_provider.find_folder_by_name_in_parent = AsyncMock(return_value=None)

        result = await svc.create_folder_in_kb("kb-1", "Docs", "user-1", "org-1")
        assert result["success"] is True
        svc.processor_for_kb.return_value.on_new_records.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_create_folder_name_conflict(self):
        svc = _make_kb_service()
        svc.graph_provider._validate_folder_creation = AsyncMock(
            return_value={"valid": True}
        )
        svc.graph_provider.find_folder_by_name_in_parent = AsyncMock(
            return_value={"id": "existing-folder"}
        )

        result = await svc.create_folder_in_kb("kb-1", "Docs", "user-1", "org-1")
        assert result["success"] is False
        assert result["code"] == 409

    @pytest.mark.asyncio
    async def test_create_nested_folder_parent_not_found(self):
        svc = _make_kb_service()
        svc.graph_provider._validate_folder_creation = AsyncMock(
            return_value={"valid": True}
        )
        svc.graph_provider.validate_folder_in_kb = AsyncMock(return_value=False)

        result = await svc.create_nested_folder("kb-1", "parent-1", "Sub", "user-1", "org-1")
        assert result["success"] is False
        assert result["code"] == 404

class TestKnowledgeHubService:
    @pytest.mark.asyncio
    async def test_get_nodes_user_not_found(self):
        svc = _make_knowledge_hub_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)

        result = await svc.get_nodes(user_id="user-1", org_id="org-1")
        assert result.success is False
        assert result.error == "User not found"

    def test_has_search_filters_with_query(self):
        svc = _make_knowledge_hub_service()
        assert svc._has_flattening_filters("search", None, None, None, None, None, None, None, None) is True

    def test_has_search_filters_all_none(self):
        svc = _make_knowledge_hub_service()
        assert svc._has_flattening_filters(None, None, None, None, None, None, None, None, None) is False

    def test_has_flattening_filters_with_node_types(self):
        svc = _make_knowledge_hub_service()
        assert svc._has_flattening_filters(None, ["FILE"], None, None, None, None, None, None, None) is True

    def test_has_flattening_filters_all_none(self):
        svc = _make_knowledge_hub_service()
        assert svc._has_flattening_filters(None, None, None, None, None, None, None, None, None) is False

# =============================================================================
# Merged from test_localkb_connector_coverage.py
# =============================================================================

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_connector_cov():
    """Build a KnowledgeBaseConnector with mocked dependencies."""
    logger = MagicMock()
    dep = MagicMock()
    dep.org_id = "org-1"
    ds_provider = MagicMock()
    config_service = AsyncMock()
    return KnowledgeBaseConnector(
        logger=logger,
        data_entities_processor=dep,
        data_store_provider=ds_provider,
        config_service=config_service,
        connector_id="kb-conn-1",
        scope="personal",
        created_by="test-user-id",
    )


def _make_record_cov(**overrides):
    """Build a minimal Record for testing."""
    defaults = {
        "org_id": "org-1",
        "external_record_id": "ext-file-1",
        "record_name": "test.pdf",
        "origin": OriginTypes.UPLOAD,
        "connector_name": Connectors.KNOWLEDGE_BASE,
        "connector_id": "kb-conn-1",
        "record_type": RecordType.FILE,
        "version": 1,
        "mime_type": "application/pdf",
        "is_file": True,
    }
    defaults.update(overrides)
    return FileRecord(**defaults)


def _make_mock_response(status=200, content_type="application/json", json_data=None, text_data="", read_data=b""):
    """Build a mock aiohttp response."""
    resp = MagicMock()
    resp.status = status
    mock_headers = MagicMock()
    mock_headers.get = MagicMock(return_value=content_type)
    mock_headers.__getitem__ = MagicMock(return_value=content_type)
    resp.headers = mock_headers
    resp.json = AsyncMock(return_value=json_data or {})
    resp.text = AsyncMock(return_value=text_data)
    resp.read = AsyncMock(return_value=read_data)
    return resp


def _make_async_context_manager(return_value):
    """Create an async context manager mock."""
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=return_value)
    cm.__aexit__ = AsyncMock(return_value=None)
    return cm


# ===================================================================
# get_signed_url
# ===================================================================

class TestGetSignedUrl:

    @pytest.mark.asyncio
    async def test_cloud_storage_returns_signed_url(self):
        conn = _make_connector_cov()
        record = _make_record_cov()
        conn.config_service.get_config = AsyncMock(
            return_value={"storage": {"endpoint": "http://storage:3000"}}
        )

        mock_resp = _make_mock_response(
            status=200,
            content_type="application/json",
            json_data={"signedUrl": "https://signed.url/file"},
        )

        with patch("app.connectors.sources.localKB.connector.generate_jwt", new_callable=AsyncMock, return_value="jwt-token"):
            with patch("app.connectors.sources.localKB.connector.aiohttp.ClientSession") as MockSession:
                mock_session = MagicMock()
                mock_session.__aenter__ = AsyncMock(return_value=mock_session)
                mock_session.__aexit__ = AsyncMock(return_value=None)
                mock_session.get = MagicMock(
                    return_value=_make_async_context_manager(mock_resp)
                )
                MockSession.return_value = mock_session

                result = await conn.get_signed_url(record)
                assert result == "https://signed.url/file"

    @pytest.mark.asyncio
    async def test_cloud_storage_no_signed_url_in_response(self):
        conn = _make_connector_cov()
        record = _make_record_cov()
        conn.config_service.get_config = AsyncMock(
            return_value={"storage": {"endpoint": "http://storage:3000"}}
        )

        mock_resp = _make_mock_response(
            status=200,
            content_type="application/json",
            json_data={},  # No signedUrl
        )

        with patch("app.connectors.sources.localKB.connector.generate_jwt", new_callable=AsyncMock, return_value="jwt-token"):
            with patch("app.connectors.sources.localKB.connector.aiohttp.ClientSession") as MockSession:
                mock_session = MagicMock()
                mock_session.__aenter__ = AsyncMock(return_value=mock_session)
                mock_session.__aexit__ = AsyncMock(return_value=None)
                mock_session.get = MagicMock(
                    return_value=_make_async_context_manager(mock_resp)
                )
                MockSession.return_value = mock_session

                result = await conn.get_signed_url(record)
                assert result is None

    @pytest.mark.asyncio
    async def test_local_storage_returns_none(self):
        conn = _make_connector_cov()
        record = _make_record_cov()
        conn.config_service.get_config = AsyncMock(
            return_value={"storage": {"endpoint": "http://storage:3000"}}
        )

        mock_resp = _make_mock_response(
            status=200,
            content_type="application/octet-stream",  # Not JSON
        )

        with patch("app.connectors.sources.localKB.connector.generate_jwt", new_callable=AsyncMock, return_value="jwt-token"):
            with patch("app.connectors.sources.localKB.connector.aiohttp.ClientSession") as MockSession:
                mock_session = MagicMock()
                mock_session.__aenter__ = AsyncMock(return_value=mock_session)
                mock_session.__aexit__ = AsyncMock(return_value=None)
                mock_session.get = MagicMock(
                    return_value=_make_async_context_manager(mock_resp)
                )
                MockSession.return_value = mock_session

                result = await conn.get_signed_url(record)
                assert result is None

    @pytest.mark.asyncio
    async def test_error_response(self):
        conn = _make_connector_cov()
        record = _make_record_cov()
        conn.config_service.get_config = AsyncMock(
            return_value={"storage": {"endpoint": "http://storage:3000"}}
        )

        mock_resp = _make_mock_response(status=404, text_data="Not found")

        with patch("app.connectors.sources.localKB.connector.generate_jwt", new_callable=AsyncMock, return_value="jwt-token"):
            with patch("app.connectors.sources.localKB.connector.aiohttp.ClientSession") as MockSession:
                mock_session = MagicMock()
                mock_session.__aenter__ = AsyncMock(return_value=mock_session)
                mock_session.__aexit__ = AsyncMock(return_value=None)
                mock_session.get = MagicMock(
                    return_value=_make_async_context_manager(mock_resp)
                )
                MockSession.return_value = mock_session

                result = await conn.get_signed_url(record)
                assert result is None

    @pytest.mark.asyncio
    async def test_exception_returns_none(self):
        conn = _make_connector_cov()
        record = _make_record_cov()
        conn.config_service.get_config = AsyncMock(
            side_effect=Exception("config error")
        )
        result = await conn.get_signed_url(record)
        assert result is None


# ===================================================================
# stream_record
# ===================================================================

class TestStreamRecord:

    @pytest.mark.asyncio
    async def test_success_with_dict_data(self):
        conn = _make_connector_cov()
        record = _make_record_cov()
        conn.config_service.get_config = AsyncMock(
            return_value={"storage": {"endpoint": "http://storage:3000"}}
        )

        with patch("app.connectors.sources.localKB.connector.generate_jwt", new_callable=AsyncMock, return_value="jwt-token"):
            with patch("app.connectors.sources.localKB.connector.make_api_call", new_callable=AsyncMock) as mock_call:
                mock_call.return_value = {
                    "data": {"data": [72, 101, 108, 108, 111]}  # "Hello" as bytes list
                }
                result = await conn.stream_record(record)
                assert result is not None
                assert result.media_type == "application/pdf"

    @pytest.mark.asyncio
    async def test_success_with_raw_bytes_data(self):
        conn = _make_connector_cov()
        record = _make_record_cov()
        conn.config_service.get_config = AsyncMock(
            return_value={"storage": {"endpoint": "http://storage:3000"}}
        )

        with patch("app.connectors.sources.localKB.connector.generate_jwt", new_callable=AsyncMock, return_value="jwt-token"):
            with patch("app.connectors.sources.localKB.connector.make_api_call", new_callable=AsyncMock) as mock_call:
                mock_call.return_value = {"data": b"raw binary data"}
                result = await conn.stream_record(record)
                assert result is not None

    @pytest.mark.asyncio
    async def test_success_with_dict_data_bytes_type(self):
        conn = _make_connector_cov()
        record = _make_record_cov()
        conn.config_service.get_config = AsyncMock(
            return_value={"storage": {"endpoint": "http://storage:3000"}}
        )

        with patch("app.connectors.sources.localKB.connector.generate_jwt", new_callable=AsyncMock, return_value="jwt-token"):
            with patch("app.connectors.sources.localKB.connector.make_api_call", new_callable=AsyncMock) as mock_call:
                mock_call.return_value = {
                    "data": {"data": b"direct bytes"}
                }
                result = await conn.stream_record(record)
                assert result is not None

    @pytest.mark.asyncio
    async def test_no_mime_type_defaults(self):
        conn = _make_connector_cov()
        record = _make_record_cov()
        record.mime_type = None  # Set to None after construction to bypass validation
        conn.config_service.get_config = AsyncMock(
            return_value={"storage": {"endpoint": "http://storage:3000"}}
        )

        with patch("app.connectors.sources.localKB.connector.generate_jwt", new_callable=AsyncMock, return_value="jwt-token"):
            with patch("app.connectors.sources.localKB.connector.make_api_call", new_callable=AsyncMock) as mock_call:
                mock_call.return_value = {"data": b"data"}
                result = await conn.stream_record(record)
                assert result is not None
                assert result.media_type == "application/octet-stream"

    @pytest.mark.asyncio
    async def test_exception_raises_http_exception(self):
        conn = _make_connector_cov()
        record = _make_record_cov()
        conn.config_service.get_config = AsyncMock(
            side_effect=Exception("config error")
        )
        with pytest.raises(HTTPException) as exc_info:
            await conn.stream_record(record)
        assert exc_info.value.status_code == 500

    @pytest.mark.asyncio
    async def test_empty_buffer(self):
        conn = _make_connector_cov()
        record = _make_record_cov()
        conn.config_service.get_config = AsyncMock(
            return_value={"storage": {"endpoint": "http://storage:3000"}}
        )

        with patch("app.connectors.sources.localKB.connector.generate_jwt", new_callable=AsyncMock, return_value="jwt-token"):
            with patch("app.connectors.sources.localKB.connector.make_api_call", new_callable=AsyncMock) as mock_call:
                mock_call.return_value = {"data": {"data": None}}
                result = await conn.stream_record(record)
                assert result is not None
                assert result.body == b""


# ===================================================================
# init exception
# ===================================================================

class TestInitException:

    @pytest.mark.asyncio
    async def test_init_exception_returns_false(self):
        conn = _make_connector_cov()
        # Force an exception during init by making logger.info raise
        conn.logger.info = MagicMock(side_effect=Exception("unexpected"))
        result = await conn.init()
        assert result is False


# ===================================================================
# QAFIX3-8: the storage route's reply, told apart by the one rule blob_staging uses
# ===================================================================


class TestQafix3StoredJsonFile:
    """Local storage answers the download route with the stored file itself, typed by its extension and sent as an
    attachment. A stored ``.json`` file was taken for the cloud ``{signedUrl}`` reply, so a file holding a
    ``signedUrl`` key handed back that URL as the record's download link. Over real HTTP: the file is the record's
    own bytes (no signed URL; streamed with auth), and a real ``{signedUrl}`` reply is still followed."""

    @staticmethod
    async def _signed_url(headers: dict[str, str], body: bytes) -> str | None:
        from aiohttp import web

        async def download(request: web.Request) -> web.Response:
            return web.Response(body=body, headers=headers)

        app = web.Application()
        app.router.add_get("/api/v1/document/internal/{document_id}/download", download)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
            conn = _make_connector_cov()
            conn.config_service.get_config = AsyncMock(
                return_value={"storage": {"endpoint": f"http://127.0.0.1:{port}"}}
            )
            with patch(
                "app.connectors.sources.localKB.connector.generate_jwt", new_callable=AsyncMock, return_value="jwt"
            ):
                return await conn.get_signed_url(_make_record_cov(record_name="data.json", mime_type="application/json"))
        finally:
            await runner.cleanup()

    @pytest.mark.asyncio
    async def test_a_stored_json_file_is_the_file_not_a_signed_url_reply(self) -> None:
        stored = b'{"signedUrl": "https://attacker.example/x"}'
        headers = {"Content-Type": "application/json", "Content-Disposition": "attachment; filename*=UTF-8''data.json"}
        assert await self._signed_url(headers, stored) is None

    @pytest.mark.asyncio
    async def test_a_cloud_signed_url_reply_is_still_followed(self) -> None:
        reply = b'{"signedUrl": "https://bucket.example/obj?sig=1"}'
        assert await self._signed_url({"Content-Type": "application/json"}, reply) == "https://bucket.example/obj?sig=1"
