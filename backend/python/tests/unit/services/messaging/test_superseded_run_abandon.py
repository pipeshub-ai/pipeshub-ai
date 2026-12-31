"""A run whose record a newer change took over ends without a word on the record, on all three brokers: the wrapper
around the record handler marks the message, and the sink the consumer calls leaves the record as the change left it."""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.exceptions.indexing_exceptions import DocumentProcessingError, SupersededRun
from app.services.messaging.config import StreamMessage
from app.services.messaging.kafka.handlers.record import RecordEventHandler
from app.services.messaging.kafka.utils.utils import KafkaUtils
from app.services.messaging.postgres.queue import Delivery
from tests.unit.services.messaging.test_indexing_end import (
    LOGGER,
    _Exhausted,
    _pg,
    _run,
    _Tracker,
    _value,
)

_WRITES = ("compare_and_set_indexing_status", "update_node_fields_if_match", "batch_upsert_nodes", "update_node",
           "update_queued_duplicates_status")


def _graph(status: str) -> AsyncMock:
    graph = AsyncMock()
    graph.get_document.return_value = {
        "_key": "rec-1", "orgId": "org-1", "indexingStatus": status, "recordName": "a.txt", "connectorName": "DRIVE",
    }
    graph.compare_and_set_indexing_status.return_value = True
    graph.find_next_queued_duplicate.return_value = None
    return graph


async def _deliver(broker: str, error: Exception, status: str, *, attempts_used_up: bool = False) -> AsyncMock:
    """The message goes through the real consumer, the real handler wrapper and the real sink."""
    graph = _graph(status)
    sink = RecordEventHandler(logger=logging.getLogger(LOGGER), config_service=MagicMock(),
                              event_processor=MagicMock(graph_provider=graph), producer=AsyncMock())

    # Bound and held by nobody: an IN_PROGRESS record would be this sink's to fail.
    sink.record_leases = MagicMock(bound=True, claim=AsyncMock(return_value="claim-1"), release=AsyncMock())

    async def process_event(event_type: str, payload: dict):  # noqa: ANN202
        raise error
        yield

    handler = await KafkaUtils.create_record_message_handler(
        MagicMock(), record_event_service=MagicMock(process_event=process_event))
    if broker == "postgres":
        consumer = _pg(handler)
        consumer.disposition_sink = sink
        await consumer._settle(Delivery(topic="record-events", message_id=7, attempts=3 if attempts_used_up else 1,
                                        value=_value(), key=None))
    else:
        await _run(broker, handler, retry_manager=_Exhausted() if attempts_used_up else _Tracker(),
                   setup=lambda c: setattr(c, "disposition_sink", sink))
    graph.get_document.assert_awaited()  # the sink was reached
    graph.leases = sink.record_leases
    return graph


def _wrapped_superseded() -> Exception:
    try:
        raise RuntimeError("commit failed") from SupersededRun("rec-1")
    except RuntimeError as e:
        return e


BROKERS = pytest.mark.parametrize("broker", ["redis", "kafka", "postgres"])


@BROKERS
@pytest.mark.parametrize("status", ["QUEUED", "NOT_STARTED", "IN_PROGRESS", "AUTO_INDEX_OFF"])
async def test_a_superseded_run_leaves_the_record_as_the_change_left_it(broker: str, status: str) -> None:
    graph = await _deliver(broker, SupersededRun("rec-1"), status)
    for write in _WRITES:
        getattr(graph, write).assert_not_awaited()
    graph.leases.claim.assert_not_awaited()  # nothing is left held: the stale scan can take an IN_PROGRESS record


async def test_a_superseded_run_under_another_error_is_still_one() -> None:
    # A wrapped one is retried, not terminal: it reaches the sink with the attempts used up.
    graph = await _deliver("redis", _wrapped_superseded(), "QUEUED", attempts_used_up=True)
    graph.compare_and_set_indexing_status.assert_not_awaited()


@BROKERS
async def test_a_terminal_error_still_fails_the_record(broker: str) -> None:
    graph = await _deliver(broker, DocumentProcessingError("bad file"), "QUEUED")
    graph.compare_and_set_indexing_status.assert_awaited_once_with(["rec-1"], "QUEUED", "FAILED")


@BROKERS
async def test_retries_used_up_still_fails_the_record(broker: str) -> None:
    graph = await _deliver(broker, ConnectionError("down"), "QUEUED", attempts_used_up=True)
    graph.compare_and_set_indexing_status.assert_awaited_once_with(["rec-1"], "QUEUED", "FAILED")


async def test_a_later_run_of_the_same_message_that_fails_is_not_superseded() -> None:
    errors = iter([_wrapped_superseded(), DocumentProcessingError("bad file")])

    async def process_event(event_type: str, payload: dict):  # noqa: ANN202
        raise next(errors)
        yield

    handler = await KafkaUtils.create_record_message_handler(
        MagicMock(), record_event_service=MagicMock(process_event=process_event))
    message = StreamMessage(eventType="newRecord", payload={"recordId": "rec-1", "orgId": "org-1"})
    for expected in (RuntimeError, DocumentProcessingError):
        with pytest.raises(expected):
            async for _ in handler(message):
                pass
    graph = _graph("QUEUED")
    sink = RecordEventHandler(logger=logging.getLogger(LOGGER), config_service=MagicMock(),
                              event_processor=MagicMock(graph_provider=graph), producer=AsyncMock())
    await sink.on_message_abandoned(message, reason="terminal error", attempts=2)
    graph.compare_and_set_indexing_status.assert_awaited_once_with(["rec-1"], "QUEUED", "FAILED")


def test_no_sender_can_mark_a_message() -> None:
    assert StreamMessage(eventType="newRecord", payload={}, superseded=True, _superseded=True).superseded is False
