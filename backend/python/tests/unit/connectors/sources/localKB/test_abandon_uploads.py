"""An upload whose record creation had an unknown outcome hands its stored files to the KB service."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import EventTypes

DOC_IDS = ["65f1c0ffee0123456789abc1", "65f1c0ffee0123456789abc2"]


def _role(service, role) -> None:
    service.graph_provider.get_user_by_user_id = AsyncMock(return_value={"id": "uk1"})
    service.graph_provider.get_user_kb_permission = AsyncMock(return_value=role)
    service.kafka_service.publish_event = AsyncMock(return_value=True)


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
    payload = {k: v for k, v in event["payload"].items() if k != "scheduledAt"}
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
