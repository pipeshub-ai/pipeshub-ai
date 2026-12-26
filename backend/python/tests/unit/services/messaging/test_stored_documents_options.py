"""deleteStoredDocuments for files that were never part of a delete: abandoned uploads."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import EventTypes
from app.core.org_context import peek
from app.utils.time_conversion import get_epoch_timestamp_in_ms

DOC = "65f1c0ffee0123456789abcd"
OTHER = "65f1c0ffee0123456789abce"


def _handler() -> tuple:
    from app.services.messaging.kafka.handlers.record import RecordEventHandler

    event_processor = MagicMock()
    event_processor.graph_provider = AsyncMock()
    event_processor.processor = MagicMock()
    event_processor.sink_orchestrator = None
    pipeline = AsyncMock()
    pipeline.purge_stored_documents = AsyncMock(return_value=[])
    event_processor.processor.indexing_pipeline = pipeline
    handler = RecordEventHandler(
        logger=MagicMock(), config_service=AsyncMock(), event_processor=event_processor, producer=AsyncMock()
    )
    return handler, pipeline


async def _run(handler, payload) -> list:
    return [e async for e in handler.process_event(EventTypes.DELETE_STORED_DOCUMENTS.value, payload)]


@pytest.mark.asyncio
async def test_upload_abandoned_still_listed_dropped_without_error_log() -> None:
    handler, pipeline = _handler()
    handler.event_processor.graph_provider.get_linked_document_ids = AsyncMock(return_value={OTHER})

    await _run(handler, {
        "orgId": "org-1", "connectorId": "kb-1", "reason": "uploadAbandoned",
        "documentIds": [DOC, OTHER], "scheduledAt": get_epoch_timestamp_in_ms(),
    })

    pipeline.purge_stored_documents.assert_awaited_once_with("org-1", [DOC])
    handler.producer.send_event.assert_not_awaited()
    handler.logger.error.assert_not_called()


@pytest.mark.asyncio
async def test_upload_abandoned_keeps_a_file_linked_outside_the_kb() -> None:
    # A file of another knowledge base or a chat is linked by a record the KB check would not see.
    handler, pipeline = _handler()
    handler.event_processor.graph_provider.get_uploaded_document_ids = AsyncMock(return_value=[])
    handler.event_processor.graph_provider.get_linked_document_ids = AsyncMock(return_value={DOC})

    await _run(handler, {"orgId": "org-1", "connectorId": "kb-1", "reason": "uploadAbandoned", "documentIds": [DOC]})

    pipeline.purge_stored_documents.assert_not_awaited()
    handler.event_processor.graph_provider.get_uploaded_document_ids.assert_not_awaited()


@pytest.mark.asyncio
async def test_without_a_reason_a_still_listed_file_is_still_rescheduled() -> None:
    handler, pipeline = _handler()
    handler.event_processor.graph_provider.get_uploaded_document_ids = AsyncMock(return_value=[OTHER])

    await _run(handler, {"orgId": "org-1", "connectorId": "kb-1", "documentIds": [DOC, OTHER]})

    pipeline.purge_stored_documents.assert_awaited_once_with("org-1", [DOC])
    assert handler.producer.send_event.await_args.kwargs["payload"]["documentIds"] == [OTHER]


@pytest.mark.asyncio
async def test_recheck_any_link_uses_linked_ids_under_org() -> None:
    handler, pipeline = _handler()
    bound = []

    async def linked(ids, *, org_id=None) -> set[str]:
        bound.append(peek().org_id if peek() else None)
        assert org_id == "org-1"
        return {OTHER}

    handler.event_processor.graph_provider.get_linked_document_ids = AsyncMock(side_effect=linked)

    await _run(handler, {
        "orgId": "org-1", "recheck": "anyLink", "reason": "abandonedUpload", "documentIds": [DOC, OTHER],
    })

    handler.event_processor.graph_provider.get_uploaded_document_ids.assert_not_awaited()
    assert bound == ["org-1"]
    pipeline.purge_stored_documents.assert_awaited_once_with("org-1", [DOC])
    handler.producer.send_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_recheck_read_failure_reschedules_not_purges() -> None:
    handler, pipeline = _handler()
    handler.event_processor.graph_provider.get_linked_document_ids = AsyncMock(side_effect=RuntimeError("down"))

    await _run(handler, {"orgId": "org-1", "recheck": "anyLink", "reason": "abandonedUpload", "documentIds": [DOC]})

    pipeline.purge_stored_documents.assert_not_awaited()
    assert handler.producer.send_event.await_args.kwargs["payload"]["documentIds"] == [DOC]
