"""An upload whose record creation had an unknown outcome hands its stored files to the KB service."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import EventTypes
from app.services.storage_documents import StorageUploadError

DOC_IDS = ["65f1c0ffee0123456789abc1", "65f1c0ffee0123456789abc2"]
MINE = SimpleNamespace(tags={"connectorId": "kb1"}, document_path="org1/PipesHub/PipesHub/KnowledgeBase/private/user1")


def _role(service, role) -> None:
    service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
    service.graph_provider.get_user_kb_permission = AsyncMock(return_value=role)
    service.kafka_service.publish_event = AsyncMock(return_value=True)


@pytest.fixture(autouse=True)
def storage(monkeypatch) -> MagicMock:
    """Storage answers every id as this caller's upload to kb1, unless a test says otherwise."""
    store = MagicMock()
    store.info_many = AsyncMock(side_effect=lambda org, ids: dict.fromkeys(ids, MINE))
    monkeypatch.setattr(
        "app.connectors.sources.localKB.handlers.kb_service.StorageDocuments", lambda *_a, **_k: store
    )
    return store


@pytest.mark.asyncio
async def test_abandon_requires_writer(service) -> None:
    _role(service, "READER")

    result = await service.abandon_uploads("kb1", "user1", "org1", DOC_IDS)

    assert result["success"] is False
    assert result["code"] == 403
    service.kafka_service.publish_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_abandon_publishes_stored_documents_with_kb_and_reason(service) -> None:
    _role(service, "WRITER")

    result = await service.abandon_uploads("kb1", "user1", "org1", [*DOC_IDS, DOC_IDS[0], ""])

    assert result == {"success": True, "code": 202, "count": 2}
    (topic, event), _ = service.kafka_service.publish_event.await_args
    assert topic == "record-events"
    assert event["eventType"] == EventTypes.DELETE_STORED_DOCUMENTS.value
    payload = {k: v for k, v in event["payload"].items() if k not in ("scheduledAt", "owedId")}
    assert payload == {
        "orgId": "org1",
        "connectorId": "kb1",
        "reason": "uploadAbandoned",
        "documentIds": DOC_IDS,
    }


@pytest.mark.asyncio
async def test_abandon_caps_ids(service) -> None:
    _role(service, "OWNER")

    result = await service.abandon_uploads("kb1", "user1", "org1", [f"doc-{i}" for i in range(501)])

    assert result["code"] == 400
    service.kafka_service.publish_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_abandon_publish_failure_asks_to_retry(service, monkeypatch) -> None:
    _role(service, "OWNER")
    service.kafka_service.publish_event = AsyncMock(return_value=False)
    monkeypatch.setattr("app.utils.retry.asyncio.sleep", AsyncMock())

    result = await service.abandon_uploads("kb1", "user1", "org1", DOC_IDS)

    assert result["code"] == 503


@pytest.mark.asyncio
async def test_abandon_ignores_ids_that_are_not_the_callers_uploads_to_this_kb(service, storage) -> None:
    _role(service, "WRITER")
    other_kb, other_user, chat_file, gone, mine = (f"doc-{i}" for i in range(5))
    storage.info_many = AsyncMock(return_value={
        other_kb: SimpleNamespace(tags={"connectorId": "kb2"}, document_path=MINE.document_path),
        other_user: SimpleNamespace(tags={"connectorId": "kb1"}, document_path="org1/PipesHub/PipesHub/KnowledgeBase/private/user2"),
        chat_file: SimpleNamespace(tags={}, document_path="org1/PipesHub/PipesHub/Chat/user1"),
        gone: None,
        mine: MINE,
    })

    result = await service.abandon_uploads("kb1", "user1", "org1", [other_kb, other_user, chat_file, gone, mine])

    assert result == {"success": True, "code": 202, "count": 1}
    (_topic, event), _ = service.kafka_service.publish_event.await_args
    assert event["payload"]["documentIds"] == [mine]


@pytest.mark.asyncio
async def test_abandon_of_only_foreign_ids_publishes_nothing(service, storage) -> None:
    _role(service, "WRITER")
    storage.info_many = AsyncMock(return_value={DOC_IDS[0]: SimpleNamespace(tags={"connectorId": "kb2"}, document_path=None)})

    result = await service.abandon_uploads("kb1", "user1", "org1", DOC_IDS[:1])

    assert result["count"] == 0
    service.kafka_service.publish_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_abandon_storage_failure_removes_nothing(service, storage) -> None:
    _role(service, "WRITER")
    storage.info_many = AsyncMock(side_effect=StorageUploadError("down"))

    result = await service.abandon_uploads("kb1", "user1", "org1", DOC_IDS)

    assert result["code"] == 503
    service.kafka_service.publish_event.assert_not_awaited()
