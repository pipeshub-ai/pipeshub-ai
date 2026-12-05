"""``deindexRecord``: a record an indexing filter now leaves out loses its index, and stays."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import EventTypes, ProgressStatus
from app.modules.indexing import unindex
from app.services.messaging.config import IndexingEvent
from tests.support.record_handler import make_record_handler

ORG, REC, VRID = "org-1", "rec-1", "vr-1"
PAYLOAD = {"orgId": ORG, "connectorId": "conn-1", "recordId": REC, "virtualRecordId": VRID}


@pytest.fixture
def handler(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    monkeypatch.setattr(unindex, "GraphDBTransformer", MagicMock(return_value=MagicMock(clear_classification=AsyncMock())))
    monkeypatch.setattr(unindex, "NamedEntityGraphWriter", MagicMock(return_value=MagicMock(clear_for_record=AsyncMock())))
    taxonomy = AsyncMock()
    monkeypatch.setattr(unindex, "delete_unreached_taxonomy_points", taxonomy)
    monkeypatch.setattr(unindex, "taxonomy_refs_from_links", lambda _links: {REC: [{"id": "t1"}]})
    h = make_record_handler()
    graph = h.event_processor.graph_provider
    graph.get_document = AsyncMock(return_value={
        "_key": REC, "orgId": ORG, "virtualRecordId": VRID, "indexingStatus": ProgressStatus.AUTO_INDEX_OFF.value,
    })
    graph.get_record_taxonomy_links = AsyncMock(return_value=[])
    graph.update_node = AsyncMock(return_value=True)
    graph.get_records_by_virtual_record_id = AsyncMock(return_value=[REC])
    graph.stage_states_delete_for_virtual_records = AsyncMock()
    processor = h.event_processor.processor
    processor.graph_provider = graph
    processor._release_skipped_content = AsyncMock()
    processor.sink_orchestrator = MagicMock(entity_vector_store=MagicMock())
    h.taxonomy = taxonomy
    h._request_code_edge_build_for_deleted = AsyncMock()
    h._hand_over_shared_copy = AsyncMock()
    return h


async def _run(h) -> list:
    return [e.event async for e in h.process_event(EventTypes.DEINDEX_RECORD.value, dict(PAYLOAD))
            if e.event != IndexingEvent.START_DOWNLOAD]


async def test_deindex_removes_vectors_entity_taxonomy_envelope(handler) -> None:
    events = await _run(handler)

    assert events == ["parsing_complete", "indexing_complete"]
    # Detaches the id, then rewrites or deletes the vectors and deletes the stored content (envelope) of that id.
    handler.event_processor.processor._release_skipped_content.assert_awaited_once_with(ORG, REC, VRID)
    handler.event_processor.graph_provider.stage_states_delete_for_virtual_records.assert_awaited_once_with([VRID])
    handler.taxonomy.assert_awaited_once()


async def test_deindex_skips_when_status_changed(handler) -> None:
    handler.event_processor.graph_provider.get_document = AsyncMock(return_value={
        "_key": REC, "orgId": ORG, "virtualRecordId": VRID, "indexingStatus": ProgressStatus.QUEUED.value,
    })

    events = await _run(handler)

    assert events == ["parsing_complete", "indexing_complete"]
    handler.event_processor.processor._release_skipped_content.assert_not_awaited()


async def test_deindex_does_not_hand_over_or_build_code_edges(handler) -> None:
    await _run(handler)

    handler._request_code_edge_build_for_deleted.assert_not_awaited()
    handler._hand_over_shared_copy.assert_not_awaited()
    handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_called()
