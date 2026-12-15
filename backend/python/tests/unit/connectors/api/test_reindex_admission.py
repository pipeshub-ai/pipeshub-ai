"""The reindex routes ask `admit_reindex` once the caller's access checks pass and before anything is
queued, so a refusal reaches the caller and publishes nothing."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.connectors.api.router import (
    reindex_connector,
    reindex_record_group,
    reindex_single_record,
)
from tests.unit.connectors.api.test_router_gaps import _mock_request

_ROUTER = "app.connectors.api.router"
_REFUSED = HTTPException(status_code=409, detail="refused")


def _single_record_graph() -> AsyncMock:
    gp = AsyncMock()
    gp.reindex_single_record = AsyncMock(return_value={
        "success": True,
        "eventData": {"eventType": "newRecord", "payload": {"recordId": "rec-1"}, "topic": "record-events"},
        "recordId": "rec-1",
        "recordName": "doc.pdf",
        "connector": "KB",
        "userRole": "OWNER",
    })
    return gp


def _record_group_graph() -> AsyncMock:
    gp = AsyncMock()
    gp.get_document = AsyncMock(return_value=None)
    gp.reindex_record_group_records = AsyncMock(return_value={
        "success": True, "connectorId": "c1", "connectorName": "Google Drive", "userKey": "uk1", "depth": 0,
    })
    return gp


def _connector_request() -> MagicMock:
    registry = AsyncMock()
    registry.get_connector_instance = AsyncMock(return_value={"type": "KB", "isActive": True, "name": "My KB"})
    return _mock_request(connector_registry=registry)


@pytest.mark.asyncio
async def test_every_reindex_is_admitted_by_default() -> None:
    from app.edition_services import admit_reindex

    assert await admit_reindex(MagicMock(), connector_id="c1") is None


@pytest.mark.asyncio
async def test_a_single_record_is_asked_about_with_its_depth() -> None:
    req = _mock_request(body={"depth": 2})
    kafka = AsyncMock()
    with patch(f"{_ROUTER}.require_connector_not_locked_for_record", new=AsyncMock()), \
         patch("app.edition_services.admit_reindex", new=AsyncMock()) as admit:
        await reindex_single_record("rec-1", req, graph_provider=_single_record_graph(), kafka_service=kafka)
    admit.assert_awaited_once_with(req, record_id="rec-1", depth=2)
    kafka.publish_event.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_refused_single_record_is_not_queued() -> None:
    kafka = AsyncMock()
    with patch(f"{_ROUTER}.require_connector_not_locked_for_record", new=AsyncMock()), \
         patch("app.edition_services.admit_reindex", new=AsyncMock(side_effect=_REFUSED)), \
         pytest.raises(HTTPException) as raised:
        await reindex_single_record("rec-1", _mock_request(), graph_provider=_single_record_graph(), kafka_service=kafka)
    assert raised.value.status_code == 409
    kafka.publish_event.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal_site", ["lock", "admission"])
async def test_a_refused_single_file_is_left_as_it_was(refusal_site: str) -> None:
    # No status write at all: not even the NOT_STARTED clear, which would reset the run's diagnostics too.
    gp = _single_record_graph()
    lock = AsyncMock(side_effect=_REFUSED if refusal_site == "lock" else None)
    admit = AsyncMock(side_effect=_REFUSED if refusal_site == "admission" else None)
    with patch(f"{_ROUTER}.require_connector_not_locked_for_record", new=lock), \
         patch("app.edition_services.admit_reindex", new=admit), \
         pytest.raises(HTTPException):
        await reindex_single_record("rec-1", _mock_request(), graph_provider=gp, kafka_service=AsyncMock())
    gp.update_indexing_status_for_record_ids.assert_not_awaited()
    gp.compare_and_set_indexing_status.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_admitted_single_file_is_cleared_then_queued() -> None:
    gp = _single_record_graph()
    order = MagicMock()
    gp.update_indexing_status_for_record_ids = AsyncMock(side_effect=lambda *a, **k: order.clear(*a))
    kafka = AsyncMock()
    kafka.publish_event = AsyncMock(side_effect=lambda *a, **k: order.publish())
    with patch(f"{_ROUTER}.require_connector_not_locked_for_record", new=AsyncMock()), \
         patch("app.edition_services.admit_reindex", new=AsyncMock()):
        await reindex_single_record("rec-1", _mock_request(), graph_provider=gp, kafka_service=kafka)
    assert [c[0] for c in order.mock_calls] == ["clear", "publish"]
    order.clear.assert_called_once_with(["rec-1"], "NOT_STARTED")
    gp.compare_and_set_indexing_status.assert_awaited_once_with(["rec-1"], "NOT_STARTED", "QUEUED")


@pytest.mark.asyncio
async def test_a_record_group_is_asked_about_with_its_connector() -> None:
    req = _mock_request()
    kafka = AsyncMock()
    with patch(f"{_ROUTER}.require_connector_not_locked_for_record_group", new=AsyncMock()), \
         patch("app.edition_services.admit_reindex", new=AsyncMock()) as admit:
        await reindex_record_group("rg-1", req, graph_provider=_record_group_graph(), kafka_service=kafka)
    admit.assert_awaited_once_with(req, connector_id="c1")
    kafka.publish_event.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_refused_record_group_is_not_queued() -> None:
    kafka = AsyncMock()
    with patch(f"{_ROUTER}.require_connector_not_locked_for_record_group", new=AsyncMock()), \
         patch("app.edition_services.admit_reindex", new=AsyncMock(side_effect=_REFUSED)), \
         pytest.raises(HTTPException) as raised:
        await reindex_record_group("rg-1", _mock_request(), graph_provider=_record_group_graph(), kafka_service=kafka)
    assert raised.value.status_code == 409
    kafka.publish_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_connector_is_asked_about_by_id() -> None:
    req = _connector_request()
    kafka = AsyncMock()
    with patch("app.edition_services.admit_reindex", new=AsyncMock()) as admit:
        await reindex_connector(connector_id="kb1", request=req, kafka_service=kafka)
    admit.assert_awaited_once_with(req, connector_id="kb1")
    kafka.publish_event.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_refused_connector_is_not_queued() -> None:
    kafka = AsyncMock()
    with patch("app.edition_services.admit_reindex", new=AsyncMock(side_effect=_REFUSED)), \
         pytest.raises(HTTPException) as raised:
        await reindex_connector(connector_id="kb1", request=_connector_request(), kafka_service=kafka)
    assert raised.value.status_code == 409
    kafka.publish_event.assert_not_awaited()
