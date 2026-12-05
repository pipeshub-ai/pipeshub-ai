"""A deleted org's records are not indexed and leave the indexing queue; a failed run that left its parse running is not
queued again for ever."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames, EventTypes, ProgressStatus
from app.indexing_main import recover_in_progress_records
from app.modules.indexing import deleted_org
from app.services.messaging.config import IndexingEvent
from tests.support.stale_scan_world import make_container, stale_scan_graph
from tests.unit.services.messaging.test_record_handler import (
    _collect_events,
    _make_handler,
)

OLD = int(time.time() * 1000) - 24 * 3600 * 1000
ORG = "org-1"


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    deleted_org.forget_cached()
    monkeypatch.setenv("STALE_INDEXING_RECOVERY_AFTER_SECONDS", "60")


def _rec(key: str, **fields: object) -> dict:
    return {"_key": key, "orgId": ORG, "origin": "UPLOAD", "recordName": f"{key}.pdf", "version": 0, **fields}


def _graph(records: list[dict], *, org_active: bool) -> tuple:
    graph, rows = stale_scan_graph(records)
    rows_reader = graph.get_document.side_effect

    async def get_document(doc_id, collection, **kw) -> dict | None:
        if collection == CollectionNames.ORGS.value:
            return {"_key": ORG, "isActive": org_active}
        return await rows_reader(doc_id, collection, **kw)

    graph.get_document = AsyncMock(side_effect=get_document)
    graph.get_all_orgs = AsyncMock(return_value=[{"_key": ORG, "isActive": org_active}])
    return graph, rows


async def test_recovery_queues_nothing_for_a_deleted_org_and_marks_its_waiting_records() -> None:
    now = int(time.time() * 1000)
    graph, rows = _graph([
        _rec("queued", indexingStatus=ProgressStatus.QUEUED.value, parsingStatus=ProgressStatus.NOT_STARTED.value),
        _rec("stale", indexingStatus=ProgressStatus.IN_PROGRESS.value, processingStartedAt=OLD),
        _rec("failed", indexingStatus=ProgressStatus.FAILED.value, parsingStatus=ProgressStatus.IN_PROGRESS.value,
             processingStartedAt=OLD),
        _rec("running", indexingStatus=ProgressStatus.IN_PROGRESS.value, processingStartedAt=now),
        _rec("done", indexingStatus=ProgressStatus.COMPLETED.value),
    ], org_active=False)
    container = make_container()

    await recover_in_progress_records(container, graph)

    assert container.kafka_consumers[0][2].send_event.await_count == 0
    for key in ("queued", "stale", "failed"):
        assert rows[key]["indexingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        assert rows[key]["parsingStatus"] == ProgressStatus.AUTO_INDEX_OFF.value
        assert rows[key]["reason"] == deleted_org.ORG_DELETED_REASON
    assert rows["running"]["indexingStatus"] == ProgressStatus.IN_PROGRESS.value, "a run that may be live is left alone"
    assert rows["done"]["indexingStatus"] == ProgressStatus.COMPLETED.value


async def test_a_failed_record_with_its_parse_left_running_is_closed_not_queued_again() -> None:
    graph, rows = _graph([
        _rec("failed", indexingStatus=ProgressStatus.FAILED.value, parsingStatus=ProgressStatus.IN_PROGRESS.value,
             processingStartedAt=OLD),
    ], org_active=True)
    container = make_container()
    for _ in range(3):
        await recover_in_progress_records(container, graph)
    assert container.kafka_consumers[0][2].send_event.await_count == 0
    assert rows["failed"]["indexingStatus"] == ProgressStatus.FAILED.value
    assert rows["failed"]["parsingStatus"] == ProgressStatus.FAILED.value


async def test_a_live_orgs_stale_record_is_still_recovered() -> None:
    graph, rows = _graph([_rec("stale", indexingStatus=ProgressStatus.IN_PROGRESS.value, processingStartedAt=OLD)],
                         org_active=True)
    container = make_container()
    await recover_in_progress_records(container, graph)
    assert container.kafka_consumers[0][2].send_event.await_count == 1
    assert rows["stale"]["indexingStatus"] == ProgressStatus.QUEUED.value


@pytest.mark.parametrize("event_type", [EventTypes.NEW_RECORD.value, EventTypes.REINDEX_RECORD.value])
async def test_the_handler_drains_an_index_event_of_a_deleted_org(event_type: str) -> None:
    handler = _make_handler()
    gp = handler.event_processor.graph_provider
    record = {"_key": "r1", "orgId": ORG, "virtualRecordId": "vr1", "indexingStatus": ProgressStatus.QUEUED.value,
              "origin": "UPLOAD", "mimeType": "application/pdf"}

    async def get_document(key, collection, **_) -> dict:
        return {"_key": ORG, "isActive": False} if collection == CollectionNames.ORGS.value else dict(record)

    gp.get_document = AsyncMock(side_effect=get_document)
    events = await _collect_events(handler, event_type, {"recordId": "r1", "orgId": ORG, "mimeType": "application/pdf"})
    assert [e.event for e in events] == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
    handler.event_processor.processor.indexing_pipeline.bulk_delete_embeddings.assert_not_called()
    gp.update_node.assert_not_called()


async def test_the_org_answer_is_cached_and_a_failed_read_is_not_a_deletion() -> None:
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value={"_key": ORG, "isActive": False})
    assert await deleted_org.org_deleted(graph, ORG, cached=True)
    assert await deleted_org.org_deleted(graph, ORG, cached=True)
    assert graph.get_document.await_count == 1
    deleted_org.forget_cached()
    graph.get_document = AsyncMock(side_effect=ConnectionError("down"))
    assert await deleted_org.org_deleted(graph, ORG, cached=True) is False
    with pytest.raises(ConnectionError):
        await deleted_org.org_deleted(graph, ORG)
    graph.get_document = AsyncMock(return_value=None)
    assert await deleted_org.org_deleted(graph, ORG) is False
