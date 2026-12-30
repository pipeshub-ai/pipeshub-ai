"""Shared fixtures for localKB KnowledgeBaseService unit tests."""

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.localKB.handlers import kb_service as kb_module
from app.connectors.sources.localKB.handlers.kb_service import KnowledgeBaseService
from app.core.org_context import for_org
from tests.support.config_double import bridge_cas

TEST_ORG = "org1"


@pytest.fixture(autouse=True)
def _restore_background_tasks() -> Iterator[None]:
    # A test that patches the module's asyncio leaves a MagicMock "task" in this module-wide set, and its
    # done-callback never fires; a later test elsewhere that awaits every background task fails on it.
    before = set(kb_module._BACKGROUND_TASKS)
    yield
    kb_module._BACKGROUND_TASKS.clear()
    kb_module._BACKGROUND_TASKS.update(before)


@pytest.fixture(autouse=True)
def _bound_org() -> Iterator[None]:
    # As in a request, where the auth middleware binds the caller's org: the service reads users in the bound org and
    # reads none where no org is bound.
    with for_org(TEST_ORG, job="unit"):
        yield


@pytest.fixture
def mock_logger():
    return MagicMock()


@pytest.fixture
def mock_graph_provider():
    provider = AsyncMock()
    # Nobody holds a grant on the KB yet; a test about existing members says so.
    provider.get_kb_permissions = AsyncMock(return_value={"users": {}, "teams": {}})
    # Like the real providers: a list, empty when nothing was uploaded.
    provider.get_uploaded_document_ids = AsyncMock(return_value=[])
    # Like the real providers: a dict, empty when no record names anyone.
    provider.get_records_people_summary = AsyncMock(return_value={})
    # The folder-depth checks compare these with a number; a bare mock can't be compared.
    provider.get_folder_depth = AsyncMock(return_value=1)
    provider.get_folder_subtree_height = AsyncMock(return_value=0)
    # Synchronous like the real providers; an AsyncMock's coroutine would read as a yes.
    provider.is_write_conflict = MagicMock(return_value=False)
    return provider


@pytest.fixture
def mock_kafka_service():
    return AsyncMock()


@pytest.fixture
def mock_processor():
    proc = AsyncMock()
    proc.on_new_records = AsyncMock()
    proc.on_record_metadata_update = AsyncMock()
    proc.on_record_content_update = AsyncMock()
    proc.on_records_deleted_cascade = AsyncMock(
        return_value={"success": True, "successfully_deleted": 1, "total_requested": 1}
    )
    proc.on_records_moved = AsyncMock()
    return proc


def make_mock_file_record(**kwargs):
    rec = MagicMock()
    rec.external_record_id = kwargs.get("external_record_id", "ext-rec1")
    rec.record_name = kwargs.get("record_name", "myfile.pdf")
    rec.parent_external_record_id = kwargs.get("parent_external_record_id")
    return rec


@pytest.fixture
def mock_config_service():
    # update_config goes through the double's own get_config/set_config, so a test that makes set_config fail sees it.
    return bridge_cas(AsyncMock())


@pytest.fixture
def service(mock_logger, mock_graph_provider, mock_kafka_service, mock_processor, mock_config_service):
    return KnowledgeBaseService(
        mock_logger,
        mock_graph_provider,
        mock_kafka_service,
        processor_for_kb=AsyncMock(return_value=mock_processor),
        config_service=mock_config_service,
    )
