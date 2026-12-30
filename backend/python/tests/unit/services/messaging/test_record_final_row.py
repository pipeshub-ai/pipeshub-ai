"""A record that finished is read once after its terminal status write: the edge-build request reuses the row the copy
release read. A failed record's edge-build request still reads the row after the FAILED write, never the copy in hand."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import EventTypes, ProgressStatus
from tests.support.record_event_harness import Harness
from tests.support.record_event_harness import make_payload as _payload
from tests.support.record_event_harness import make_record as _record

CODE = {
    "_key": "rec-1", "connectorName": "GitLab", "connectorId": "conn-1", "orgId": "org-1",
    "recordGroupId": "repo-1-code-repository",
}


def _edge_request(harness: Harness) -> Any:  # noqa: ANN401
    edge = harness.handler._request_code_edge_build_if_repo_drained
    edge.assert_awaited_once()
    return edge.await_args


async def test_a_finished_record_asks_for_its_edge_build_from_the_row_read_after_its_last_write() -> None:
    harness = Harness(_record(indexingStatus="QUEUED"))
    final = {**CODE, "indexingStatus": ProgressStatus.COMPLETED.value}
    harness.handler._release_queued_copies = AsyncMock(return_value=final)
    await harness.run(_payload(parseNow=False))
    harness.handler._release_queued_copies.assert_awaited_once_with("rec-1")
    assert _edge_request(harness).kwargs.get("final") is final


async def test_a_record_failed_for_good_asks_with_no_row_so_the_failed_one_is_read() -> None:
    # The copy in hand predates the FAILED write; passing it as the final row would see the record still running.
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = ValueError("not a deck")
    with pytest.raises(Exception):  # noqa: B017  (the failure goes back to the consumer)
        await harness.run(_payload(parseNow=False, is_final_failure=True))
    assert any(write.get("indexingStatus") == ProgressStatus.FAILED.value for write in harness.writes())
    assert _edge_request(harness).kwargs.get("final") is None


async def test_the_final_row_stands_in_for_the_re_read() -> None:
    harness = Harness(None)
    handler = harness.handler
    del handler._request_code_edge_build_if_repo_drained  # the real method, not the harness's mock
    final = {**CODE, "indexingStatus": ProgressStatus.COMPLETED.value}
    graph = harness.graph
    graph.get_document = AsyncMock()
    graph.has_nodes_by_filters = AsyncMock(return_value=False)
    graph.get_nodes_by_filters = AsyncMock(return_value=[])
    graph.upsert_sync_point = AsyncMock()
    redis = MagicMock()
    redis.set = AsyncMock(return_value=True)
    redis.aclose = AsyncMock()
    with patch("app.services.messaging.kafka.handlers.record.redis_from_config_service", AsyncMock(return_value=redis)):
        await handler._request_code_edge_build_if_repo_drained("rec-1", dict(CODE), final=final)
    graph.get_document.assert_not_awaited()
    handler.producer.send_event.assert_awaited_once()
    assert handler.producer.send_event.await_args.kwargs["event_type"] == EventTypes.BUILD_CODE_EDGES.value


async def test_the_copy_release_returns_the_row_it_read() -> None:
    harness = Harness(None)
    handler = harness.handler
    del handler._release_queued_copies
    row = {**CODE, "indexingStatus": ProgressStatus.FAILED.value, "virtualRecordId": "vr-1"}
    harness.graph.get_document = AsyncMock(return_value=row)
    handler._trigger_next_queued_duplicate = AsyncMock()
    assert await handler._release_queued_copies("rec-1") is row
    harness.graph.get_document.assert_awaited_once_with("rec-1", "records", raise_on_error=True)


async def test_the_copy_release_of_a_gone_record_returns_nothing() -> None:
    harness = Harness(None)
    del harness.handler._release_queued_copies
    assert await harness.handler._release_queued_copies("rec-1") is None
