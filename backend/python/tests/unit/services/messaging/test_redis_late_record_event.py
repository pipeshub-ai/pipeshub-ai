"""A ``newRecord`` that outlived the envelope's signature age only by waiting in its stream is indexed, not dropped.

The age check counts from the signature, so a backlog longer than ``ENVELOPE_MAX_AGE_SECONDS`` made the Redis indexing
consumer reject valid events as stale and leave their records QUEUED. The consumer now tells the opener when the server
took the entry (the time in its id): a ``newRecord`` signed inside the signature age of that moment runs however long it
then waited, a copy written to the stream again later is as stale as before, and every other event type keeps the check.
"""
from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING

import pytest

from app.core import envelope
from app.core.org_context import OrgContext
from app.plugins.telemetry.modules import envelope_metrics
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    StreamMessage,
)
from app.utils.indexing_timing import note
from app.utils.structured_logging import DefaultLoggingProvider
from tests.unit.services.messaging.test_indexing_message_binding import LOGGER, _redis

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

STREAM = "record-events"
WAITED = 920  # seconds behind a backlog: past the 900 s signature age
PAYLOAD = {"orgId": "org_a", "recordId": "rec-1", "connectorId": "conn-1", "extension": "txt", "mimeType": "text/plain"}


@pytest.fixture(autouse=True)
def _enforced(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> bytes:
    """Signed messages are verified and stale ones rejected, as a deployment that signs runs."""
    key = envelope.derive_key("test-late-record-event-secret")

    async def keys() -> tuple[bytes, ...]:
        return (key,)

    monkeypatch.setattr(envelope, "_keys", keys)
    monkeypatch.setenv("ORG_CONTEXT_MODE", "enforce")
    monkeypatch.setenv("MAX_DELIVERY_ATTEMPTS", "3")
    monkeypatch.setattr("app.utils.logger.get_provider", lambda: DefaultLoggingProvider())
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    caplog.set_level(logging.INFO, logger=envelope.__name__)
    return key


def _entry(key: bytes, event_type: str = "newRecord", *, signed_ago: int = WAITED, added_ago: float | None = None) -> tuple[str, dict[str, str]]:
    """A stream entry (id, fields) of a message signed ``signed_ago`` seconds ago and added ``added_ago`` seconds ago
    (by default one second after it was signed)."""
    issued = int(time.time()) - signed_ago
    added = issued + 1 if added_ago is None else time.time() - added_ago
    message = envelope.sign(key, STREAM, PAYLOAD, OrgContext("org_a", None, "service", "test", "req-1"),
                            event_type=event_type, issued_at=issued)
    return f"{int(added * 1000)}-0", {"value": json.dumps(message)}


def _late() -> float:
    return envelope_metrics.LATE_ACCEPTED._metric.labels(STREAM, "newRecord")._value.get()


def _stale_rejected(event_type: str = "newRecord") -> float:
    return envelope_metrics.REJECTED._metric.labels(STREAM, "stale", event_type)._value.get()


def _handler(calls: list[StreamMessage], **noted: object) -> object:
    async def handler(message: StreamMessage) -> AsyncGenerator[PipelineEvent, None]:
        calls.append(message)
        if noted:
            note(**noted)  # what the record handler notes for a record that is gone or already indexed
        for event in (IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE):
            yield PipelineEvent(event=event, data=PipelineEventData(record_id="rec-1"))

    return handler


def _end(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    [end] = [r for r in caplog.records if r.name == LOGGER and r.getMessage() == "index.end"]
    return end


def _above_info(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno > logging.INFO]


class TestParse:
    async def test_a_new_record_event_that_waited_in_the_stream_is_parsed(self, _enforced: bytes, caplog: pytest.LogCaptureFixture) -> None:
        message_id, fields = _entry(_enforced)
        late, rejected = _late(), _stale_rejected()

        parsed = await _redis()._parse_message(message_id, fields, STREAM)

        assert parsed is not None and parsed.eventType == "newRecord" and parsed.payload["recordId"] == "rec-1"
        assert parsed.org_ctx.org_id == "org_a" and WAITED <= parsed.late_seconds < WAITED + 60
        assert (_late(), _stale_rejected()) == (late + 1, rejected)
        assert _above_info(caplog) == []
        [line] = [r for r in caplog.records if r.name == envelope.__name__]
        assert line.levelno == logging.INFO and "event_type=newRecord" in line.getMessage()

    async def test_an_old_envelope_added_to_the_stream_again_is_still_rejected(self, _enforced: bytes, caplog: pytest.LogCaptureFixture) -> None:
        """A replay: the copy's entry id is the time of the second write, long after the signature."""
        message_id, fields = _entry(_enforced, added_ago=2)
        late, rejected = _late(), _stale_rejected()

        assert await _redis()._parse_message(message_id, fields, STREAM) is None

        assert (_late(), _stale_rejected()) == (late, rejected + 1)
        [line] = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert "reason=stale" in line.getMessage() and "event_type=newRecord" in line.getMessage()

    @pytest.mark.parametrize("event_type", ["deleteRecord", "updateRecord", "reindexRecord", "purgePaidResults"])
    async def test_another_event_type_that_waited_is_rejected_as_before(self, _enforced: bytes, event_type: str) -> None:
        message_id, fields = _entry(_enforced, event_type)
        late, rejected = _late(), _stale_rejected(event_type)

        assert await _redis()._parse_message(message_id, fields, STREAM) is None

        assert (_late(), _stale_rejected(event_type)) == (late, rejected + 1)

    async def test_an_event_inside_the_signature_age_is_not_marked(self, _enforced: bytes) -> None:
        message_id, fields = _entry(_enforced, signed_ago=30)
        late = _late()

        parsed = await _redis()._parse_message(message_id, fields, STREAM)

        assert parsed is not None and parsed.late_seconds is None and _late() == late


class TestDelivery:
    async def test_a_late_new_record_event_is_indexed_and_its_end_line_says_it_was_late(
        self, _enforced: bytes, caplog: pytest.LogCaptureFixture,
    ) -> None:
        message_id, fields = _entry(_enforced)
        consumer, calls = _redis(), []
        consumer.message_handler = _handler(calls)

        assert await consumer._process_message_wrapper(STREAM, message_id, fields) is True

        [message] = calls
        assert message.eventType == "newRecord" and message.payload["recordId"] == "rec-1"
        consumer._ack_message.assert_awaited_once_with(STREAM, message_id)
        end = _end(caplog)
        assert (end.levelno, end.outcome, end.disposition, end.record_id) == (logging.INFO, "success", "ack", "rec-1")
        assert WAITED <= end.late_seconds < WAITED + 60
        assert _above_info(caplog) == []

    @pytest.mark.parametrize("reason", ["not_found", "in_trash", "already_indexed"])
    async def test_a_late_event_for_a_record_that_no_longer_wants_indexing_is_an_info_skip(
        self, _enforced: bytes, caplog: pytest.LogCaptureFixture, reason: str,
    ) -> None:
        """The record handler reads the record as it is now and notes the skip; the delivery ends acknowledged at INFO."""
        message_id, fields = _entry(_enforced)
        consumer, calls = _redis(), []
        consumer.message_handler = _handler(calls, outcome="skipped", reason=reason)

        assert await consumer._process_message_wrapper(STREAM, message_id, fields) is True

        end = _end(caplog)
        assert (end.levelno, end.outcome, end.disposition, end.reason) == (logging.INFO, "skipped", "ack", reason)
        assert WAITED <= end.late_seconds < WAITED + 60
        assert _above_info(caplog) == []

    async def test_a_replayed_envelope_never_reaches_the_handler(self, _enforced: bytes, caplog: pytest.LogCaptureFixture) -> None:
        message_id, fields = _entry(_enforced, added_ago=2)
        consumer, calls = _redis(), []
        consumer.message_handler = _handler(calls)

        await consumer._process_message_wrapper(STREAM, message_id, fields)

        assert calls == []
        consumer._ack_message.assert_awaited_once_with(STREAM, message_id)  # dead-lettered, as before
        assert any("reason=stale" in r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR)

    async def test_an_event_that_did_not_wait_has_no_late_field(self, _enforced: bytes, caplog: pytest.LogCaptureFixture) -> None:
        message_id, fields = _entry(_enforced, signed_ago=30)
        consumer, calls = _redis(), []
        consumer.message_handler = _handler(calls)

        assert await consumer._process_message_wrapper(STREAM, message_id, fields) is True

        assert len(calls) == 1 and not hasattr(_end(caplog), "late_seconds")
