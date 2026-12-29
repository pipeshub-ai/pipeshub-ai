"""DELETE /api/v1/records/{record_id}: an uploaded file's removal is scheduled before the record goes."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import EventTypes
from app.connectors.api.router import delete_record
from tests.support.record_access import InMemoryRecordAccess

DOC_ID = "65f1c0ffee0123456789abcd"


def _request() -> MagicMock:
    user = {"userId": "user-a", "orgId": "org-a"}
    req = MagicMock()
    req.state.user.get = lambda k, default=None: user.get(k, default)
    req.app.container.logger.return_value = MagicMock()
    # Platform settings never saved (soft delete off). A config service that cannot be read refuses the delete.
    config = req.app.container.config_service.return_value
    config.get_config = AsyncMock(return_value={})
    config.create_config_if_absent = AsyncMock(return_value=True)
    config.delete_config = AsyncMock(return_value=True)
    return req


def _provider(origin: str = "UPLOAD") -> AsyncMock:
    connector_name = "KB" if origin == "UPLOAD" else "DRIVE"
    provider = AsyncMock()
    InMemoryRecordAccess().readable("user-a", "org-a", "r1", origin=origin, connectorName=connector_name).serve(provider)
    provider.get_document = AsyncMock(return_value={"id": "r1", "connectorId": "kb-1", "origin": origin})
    provider.get_uploaded_document_ids = AsyncMock(return_value=[DOC_ID])
    provider._get_kb_context_for_record = AsyncMock(return_value={"kb_id": "kb-1"})
    provider.get_user_by_user_id = AsyncMock(return_value={"id": "ukey-a"})
    provider.get_user_kb_permission = AsyncMock(return_value="WRITER")
    provider.delete_record = AsyncMock(return_value={"success": True, "eventData": None})
    return provider


@pytest.mark.asyncio
async def test_the_removal_is_published_before_the_record_is_deleted():
    provider, kafka, order = _provider(), AsyncMock(), []
    kafka.publish_event = AsyncMock(side_effect=lambda topic, event: order.append(event["eventType"]))
    provider.delete_record.side_effect = lambda **_: order.append("delete") or {"success": True, "eventData": None}

    result = await delete_record("r1", _request(), provider, kafka)

    assert result["success"] is True
    assert order == [EventTypes.DELETE_STORED_DOCUMENTS.value, "delete"]
    provider.get_uploaded_document_ids.assert_awaited_once_with("kb-1", under_record_ids=["r1"])
    payload = kafka.publish_event.await_args.args[1]["payload"]
    assert {k: v for k, v in payload.items() if k not in ("scheduledAt", "owedId")} == {
        "orgId": "org-a", "connectorId": "kb-1", "documentIds": [DOC_ID],
    }


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_saved_as_owed_is_not_deleted() -> None:
    provider, kafka, request = _provider(), AsyncMock(), _request()
    request.app.container.config_service.return_value.create_config_if_absent.side_effect = ConnectionError("store down")

    with pytest.raises(HTTPException) as caught:
        await delete_record("r1", request, provider, kafka)

    assert caught.value.status_code == 503
    assert "nothing was deleted" in caught.value.detail
    kafka.publish_event.assert_not_awaited()
    provider.delete_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_removal_that_cannot_be_published_deletes_nothing():
    provider, kafka = _provider(), AsyncMock()
    kafka.publish_event = AsyncMock(side_effect=RuntimeError("broker down"))

    with patch("app.utils.retry.asyncio.sleep", AsyncMock()), pytest.raises(HTTPException) as caught:
        await delete_record("r1", _request(), provider, kafka)

    assert caught.value.status_code == 503
    assert "nothing was deleted" in caught.value.detail
    assert kafka.publish_event.await_count == 3
    provider.delete_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_removal_the_broker_refuses_deletes_nothing() -> None:
    provider, kafka = _provider(), AsyncMock()
    kafka.publish_event = AsyncMock(return_value=False)

    with patch("app.utils.retry.asyncio.sleep", AsyncMock()), pytest.raises(HTTPException) as caught:
        await delete_record("r1", _request(), provider, kafka)

    assert caught.value.status_code == 503
    assert kafka.publish_event.await_count == 3
    provider.delete_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_connector_record_schedules_no_storage_removal():
    provider, kafka = _provider(origin="CONNECTOR"), AsyncMock()

    with pytest.raises(HTTPException) as caught:
        await delete_record("r1", _request(), provider, kafka)

    assert caught.value.status_code == 403
    provider.get_uploaded_document_ids.assert_not_awaited()
    kafka.publish_event.assert_not_awaited()
    provider.delete_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_read_deletes_nothing() -> None:
    provider, kafka = _provider(), AsyncMock()
    provider.get_document = AsyncMock(side_effect=RuntimeError("graph 503"))

    with pytest.raises(HTTPException) as caught:
        await delete_record("r1", _request(), provider, kafka)

    assert caught.value.status_code == 503
    provider.get_document.assert_awaited_once()
    assert provider.get_document.await_args.kwargs == {"raise_on_error": True}
    provider.delete_record.assert_not_awaited()
    kafka.publish_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["READER", None])
async def test_a_refused_delete_publishes_and_deletes_nothing(role: str | None) -> None:
    provider, kafka = _provider(), AsyncMock()
    provider.get_user_kb_permission = AsyncMock(return_value=role)

    with pytest.raises(HTTPException) as caught:
        await delete_record("r1", _request(), provider, kafka)

    assert (caught.value.status_code, caught.value.detail) == (403, "User lacks permission to delete records")
    kafka.publish_event.assert_not_awaited()
    # A role given just now would let the provider delete the record with no removal scheduled for its file.
    provider.delete_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_record_with_no_knowledge_base_publishes_and_deletes_nothing() -> None:
    """The context read also answers None when it fails, so the delete must not go on without the removal."""
    provider, kafka = _provider(), AsyncMock()
    provider._get_kb_context_for_record = AsyncMock(return_value=None)

    with pytest.raises(HTTPException) as caught:
        await delete_record("r1", _request(), provider, kafka)

    assert (caught.value.status_code, caught.value.detail) == (404, "Knowledge base context not found for record r1")
    kafka.publish_event.assert_not_awaited()
    provider.delete_record.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_role_that_cannot_be_read_publishes_and_deletes_nothing() -> None:
    provider, kafka = _provider(), AsyncMock()
    provider.get_user_kb_permission = AsyncMock(side_effect=RuntimeError("graph down"))

    with pytest.raises(HTTPException) as caught:
        await delete_record("r1", _request(), provider, kafka)

    assert caught.value.status_code >= 500
    kafka.publish_event.assert_not_awaited()
    provider.delete_record.assert_not_awaited()
