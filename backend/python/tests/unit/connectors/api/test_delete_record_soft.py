"""DELETE /api/v1/records/{id}: a collection delete is permanent, whatever ENABLE_SOFT_DELETE says."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from app.config.constants.arangodb import OriginTypes
from tests.support.record_access import InMemoryRecordAccess
from tests.unit.connectors.api.test_router_part1 import _mock_request

ROUTER = "app.connectors.api.router"


def _graph(result: dict, origin: str = OriginTypes.UPLOAD.value, **record: str) -> AsyncMock:
    graph = AsyncMock()
    # The route deletes KB uploads only; a synced record is refused before this point.
    InMemoryRecordAccess().readable("user-1", "org-1", "rec-1", origin=origin, **record).serve(graph)
    graph.get_user_kb_permission = AsyncMock(return_value="WRITER")
    graph.delete_record = AsyncMock(return_value=result)
    return graph


def _request() -> MagicMock:
    container = MagicMock()
    container.logger = MagicMock(return_value=MagicMock())
    return _mock_request(container=container)


async def test_a_collection_delete_is_permanent() -> None:
    """The trash only holds what a connector's source deleted; ENABLE_SOFT_DELETE is on by default."""
    from app.connectors.api.router import delete_record

    graph = _graph({
        "success": True,
        "eventData": {"eventType": "deleteRecord", "topic": "record-events", "payload": {"recordId": "rec-1"}},
    })
    kafka = AsyncMock()
    result = await delete_record("rec-1", _request(), graph, kafka)

    assert graph.delete_record.await_args.kwargs["soft_delete"] is False
    assert "softDeleted" not in result
    assert kafka.publish_event.await_args.args[1]["eventType"] == "deleteRecord"
    kafka.publish_events.assert_not_awaited()


@pytest.mark.parametrize("connector_name", ["DRIVE", "DROPBOX", "CONFLUENCE"])
async def test_a_user_cannot_delete_a_synced_record(connector_name: str) -> None:
    """Only connectors trash synced records, so a synced parent in the trash was deleted at the source."""
    from app.connectors.api.router import delete_record

    graph = _graph({"success": True}, origin=OriginTypes.CONNECTOR.value, connectorName=connector_name)
    kafka = AsyncMock()
    with pytest.raises(HTTPException) as refused:
        await delete_record("rec-1", _request(), graph, kafka)

    assert refused.value.status_code == 403
    graph.delete_record.assert_not_awaited()
    graph.soft_delete_records.assert_not_awaited()
    kafka.publish_event.assert_not_awaited()
