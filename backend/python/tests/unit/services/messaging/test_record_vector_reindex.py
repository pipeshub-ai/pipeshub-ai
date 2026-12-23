"""A vector-only rebuild re-embeds the stored blocks, so the record's ``isVLMOcrProcessed`` is the stored blob's, never the graph's."""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config.constants.arangodb import EventTypes
from tests.support.record_handler import make_record_handler
from tests.unit.services.messaging.test_vector_only_parser_identity import DOC


async def _rebuild(doc: dict, blob_extra: dict) -> MagicMock:
    handler = make_record_handler()
    handler.event_processor.graph_provider.get_document = AsyncMock(return_value=doc)
    handler.event_processor.processor.indexing_pipeline.delete_points_for_virtual_record = AsyncMock()
    sink = MagicMock()
    sink.blob_storage.get_record_from_storage = AsyncMock(return_value={
        "block_containers": {"blocks": [{"index": 0, "type": "text", "data": "hello"}], "block_groups": []},
        **blob_extra,
    })
    sink.index = AsyncMock()
    sink.reproject_named_entities = AsyncMock()
    handler.event_processor.sink_orchestrator = sink
    payload = {
        "recordId": "rec-1", "orgId": "org-1", "virtualRecordId": "vr-1", "mimeType": doc["mimeType"],
        "forceReindex": True, "vectorDbOnly": True,
    }
    async for _ in handler.process_event(EventTypes.REINDEX_RECORD.value, payload):
        pass
    return sink


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("blob_extra", "graph_flag", "expected"),
    [
        ({"is_vlm_ocr_processed": True}, False, True),
        ({}, True, False),
        ({"is_vlm_ocr_processed": False}, True, False),
        ({"is_vlm_ocr_processed": None}, True, False),
    ],
    ids=["blob-true", "blob-absent", "blob-false", "blob-null"],
)
async def test_a_vector_only_reindex_stamps_the_blob_flag(blob_extra: dict, graph_flag: bool, expected: bool) -> None:
    sink = await _rebuild({**DOC, "isVLMOcrProcessed": graph_flag}, blob_extra)

    assert sink.index.await_args.args[0].record.is_vlm_ocr_processed is expected
