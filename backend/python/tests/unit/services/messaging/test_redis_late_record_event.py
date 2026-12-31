"""An event that indexes a record and outlived the envelope's signature age only by waiting in its stream is processed.

The age check counts from the signature, so a backlog longer than ``ENVELOPE_MAX_AGE_SECONDS`` made the Redis indexing
consumer reject valid events as stale and leave their records QUEUED. The consumer now tells the opener when the server
took the entry (the time in its id): a ``newRecord``, ``updateRecord`` or ``reindexRecord`` signed inside the signature
age of that moment runs however long it then waited, a copy written to the stream again later is as stale as before, and
every other event type keeps the check. A ``stageJob`` (classification, named entities) is treated the same way: dropped,
it left its stage QUEUED until the sweep's six-hour backstop.
"""
from __future__ import annotations

import json
import logging
import time
from typing import TYPE_CHECKING

import pytest

from app.config.constants.arangodb import EventTypes, ProgressStatus
from app.core import envelope
from app.core.org_context import OrgContext
from app.events.events import EventProcessor
from app.modules.indexing.connector_off_events import already_indexed
from app.plugins.telemetry.modules import envelope_metrics
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    StreamMessage,
)
from app.utils.indexing_timing import note
from app.utils.structured_logging import DefaultLoggingProvider
from tests.support.stage_worker_harness import WorkerHarness, make_job
from tests.unit.services.messaging.test_indexing_message_binding import LOGGER, _redis

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from app.modules.pipeline.models import StageJob

STREAM = "record-events"
WAITED = 920  # seconds behind a backlog: past the 900 s signature age
PAYLOAD = {"orgId": "org_a", "recordId": "rec-1", "connectorId": "conn-1", "extension": "txt", "mimeType": "text/plain"}
INDEXING_EVENTS = pytest.mark.parametrize("event_type", ["newRecord", "updateRecord", "reindexRecord"])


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


def _entry(
    key: bytes, event_type: str = "newRecord", *, signed_ago: int = WAITED, added_ago: float | None = None, **extra: object,
) -> tuple[str, dict[str, str]]:
    """A stream entry (id, fields) of a message signed ``signed_ago`` seconds ago and added ``added_ago`` seconds ago
    (by default one second after it was signed), its payload with ``extra``."""
    issued = int(time.time()) - signed_ago
    added = issued + 1 if added_ago is None else time.time() - added_ago
    message = envelope.sign(key, STREAM, {**PAYLOAD, **extra}, OrgContext("org_a", None, "service", "test", "req-1"),
                            event_type=event_type, issued_at=issued)
    return f"{int(added * 1000)}-0", {"value": json.dumps(message)}


def _late(event_type: str = "newRecord") -> float:
    return envelope_metrics.LATE_ACCEPTED._metric.labels(STREAM, event_type)._value.get()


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
    @INDEXING_EVENTS
    async def test_an_indexing_event_that_waited_in_the_stream_is_parsed(
        self, _enforced: bytes, caplog: pytest.LogCaptureFixture, event_type: str,
    ) -> None:
        message_id, fields = _entry(_enforced, event_type)
        late, rejected = _late(event_type), _stale_rejected(event_type)

        parsed = await _redis()._parse_message(message_id, fields, STREAM)

        assert parsed is not None and parsed.eventType == event_type and parsed.payload["recordId"] == "rec-1"
        assert parsed.org_ctx.org_id == "org_a" and WAITED <= parsed.late_seconds < WAITED + 60
        assert (_late(event_type), _stale_rejected(event_type)) == (late + 1, rejected)
        assert _above_info(caplog) == []
        [line] = [r for r in caplog.records if r.name == envelope.__name__]
        assert line.levelno == logging.INFO and f"event_type={event_type}" in line.getMessage()

    @INDEXING_EVENTS
    async def test_an_old_envelope_added_to_the_stream_again_is_still_rejected(
        self, _enforced: bytes, caplog: pytest.LogCaptureFixture, event_type: str,
    ) -> None:
        """A replay, or an envelope first written long after it was signed: the entry id is the time of that write."""
        message_id, fields = _entry(_enforced, event_type, added_ago=2)
        late, rejected = _late(event_type), _stale_rejected(event_type)

        assert await _redis()._parse_message(message_id, fields, STREAM) is None

        assert (_late(event_type), _stale_rejected(event_type)) == (late, rejected + 1)
        [line] = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert "reason=stale" in line.getMessage() and f"event_type={event_type}" in line.getMessage()

    @INDEXING_EVENTS
    async def test_an_envelope_one_second_too_old_when_it_entered_the_stream_is_rejected(self, _enforced: bytes, event_type: str) -> None:
        message_id, fields = _entry(_enforced, event_type, signed_ago=WAITED, added_ago=WAITED - 901)
        late, rejected = _late(event_type), _stale_rejected(event_type)

        assert await _redis()._parse_message(message_id, fields, STREAM) is None

        assert (_late(event_type), _stale_rejected(event_type)) == (late, rejected + 1)

    @pytest.mark.parametrize("event_type", ["deleteRecord", "deindexRecord", "purgePaidResults", "syncVectorMembership"])
    async def test_another_event_type_that_waited_is_rejected_as_before(self, _enforced: bytes, event_type: str) -> None:
        message_id, fields = _entry(_enforced, event_type)
        late, rejected = _late(event_type), _stale_rejected(event_type)

        assert await _redis()._parse_message(message_id, fields, STREAM) is None

        assert (_late(event_type), _stale_rejected(event_type)) == (late, rejected + 1)

    async def test_an_event_inside_the_signature_age_is_not_marked(self, _enforced: bytes) -> None:
        message_id, fields = _entry(_enforced, signed_ago=30)
        late = _late()

        parsed = await _redis()._parse_message(message_id, fields, STREAM)

        assert parsed is not None and parsed.late_seconds is None and _late() == late

    @INDEXING_EVENTS
    async def test_a_late_event_loses_the_download_url_it_was_published_with(self, _enforced: bytes, event_type: str) -> None:
        """That URL can serve the file as it was then; without it the record handler asks the connector for the content."""
        message_id, fields = _entry(_enforced, event_type, signedUrl="https://files.test/v1")

        parsed = await _redis()._parse_message(message_id, fields, STREAM)

        assert parsed is not None and parsed.late_seconds is not None
        assert "signedUrl" not in parsed.payload and parsed.payload["recordId"] == "rec-1"

    async def test_an_event_inside_the_signature_age_keeps_its_download_url(self, _enforced: bytes) -> None:
        message_id, fields = _entry(_enforced, "updateRecord", signed_ago=30, signedUrl="https://files.test/v1")

        parsed = await _redis()._parse_message(message_id, fields, STREAM)

        assert parsed is not None and parsed.payload["signedUrl"] == "https://files.test/v1"


class TestDelivery:
    @INDEXING_EVENTS
    async def test_a_late_indexing_event_is_processed_and_its_end_line_says_it_was_late(
        self, _enforced: bytes, caplog: pytest.LogCaptureFixture, event_type: str,
    ) -> None:
        message_id, fields = _entry(_enforced, event_type)
        consumer, calls = _redis(), []
        consumer.message_handler = _handler(calls)

        assert await consumer._process_message_wrapper(STREAM, message_id, fields) is True

        [message] = calls
        assert message.eventType == event_type and message.payload["recordId"] == "rec-1"
        consumer._ack_message.assert_awaited_once_with(STREAM, message_id)
        end = _end(caplog)
        assert (end.levelno, end.outcome, end.disposition, end.record_id) == (logging.INFO, "success", "ack", "rec-1")
        assert WAITED <= end.late_seconds < WAITED + 60
        assert _above_info(caplog) == []

    @INDEXING_EVENTS
    @pytest.mark.parametrize("reason", ["not_found", "in_trash", "already_indexed"])
    async def test_a_late_event_for_a_record_that_no_longer_wants_indexing_is_an_info_skip(
        self, _enforced: bytes, caplog: pytest.LogCaptureFixture, reason: str, event_type: str,
    ) -> None:
        """The record handler reads the record as it is now and notes the skip; the delivery ends acknowledged at INFO."""
        message_id, fields = _entry(_enforced, event_type)
        consumer, calls = _redis(), []
        consumer.message_handler = _handler(calls, outcome="skipped", reason=reason)

        assert await consumer._process_message_wrapper(STREAM, message_id, fields) is True

        end = _end(caplog)
        assert (end.levelno, end.outcome, end.disposition, end.reason) == (logging.INFO, "skipped", "ack", reason)
        assert WAITED <= end.late_seconds < WAITED + 60
        assert _above_info(caplog) == []

    @INDEXING_EVENTS
    async def test_a_replayed_envelope_never_reaches_the_handler(
        self, _enforced: bytes, caplog: pytest.LogCaptureFixture, event_type: str,
    ) -> None:
        message_id, fields = _entry(_enforced, event_type, added_ago=2)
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


class TestStageJob:
    """A classification job through the Redis consumer and the real stage handler."""

    TOPIC = "pipeline.classify"

    def _stage_entry(self, key: bytes, job: StageJob, *, added_ago: float | None = None) -> tuple[str, dict[str, str]]:
        issued = int(time.time()) - WAITED
        added = issued + 1 if added_ago is None else time.time() - added_ago
        message = envelope.sign(
            key, self.TOPIC, job.model_dump(mode="json", by_alias=True),
            OrgContext(job.org_id, None, "service", "test", "req-1"), event_type="stageJob", issued_at=issued,
        )
        return f"{int(added * 1000)}-0", {"value": json.dumps(message)}

    async def test_a_job_that_waited_in_the_stream_runs_and_completes_its_stage(
        self, _enforced: bytes, caplog: pytest.LogCaptureFixture,
    ) -> None:
        harness, job, consumer = WorkerHarness(), make_job(), _redis()
        harness.seed(job)
        consumer.message_handler = harness.handler
        message_id, fields = self._stage_entry(_enforced, job)

        assert await consumer._process_message_wrapper(self.TOPIC, message_id, fields) is True

        assert harness.stage.runs == 1 and harness.state(job).status is ProgressStatus.COMPLETED
        consumer._ack_message.assert_awaited_once_with(self.TOPIC, message_id)
        end = _end(caplog)
        assert (end.outcome, end.disposition) == ("success", "ack") and WAITED <= end.late_seconds < WAITED + 60

    async def test_a_late_job_whose_output_is_current_does_not_run_the_stage_again(self, _enforced: bytes) -> None:
        harness, job, consumer = WorkerHarness(), make_job(), _redis()
        harness.seed(job, ProgressStatus.COMPLETED, fingerprint=harness.expected_fingerprint(job))
        consumer.message_handler = harness.handler
        message_id, fields = self._stage_entry(_enforced, job)

        assert await consumer._process_message_wrapper(self.TOPIC, message_id, fields) is True

        assert harness.stage.runs == 0 and harness.state(job).status is ProgressStatus.COMPLETED

    async def test_an_old_job_added_to_the_stream_again_never_reaches_the_stage(self, _enforced: bytes) -> None:
        harness, job, consumer = WorkerHarness(), make_job(), _redis()
        harness.seed(job)
        consumer.message_handler = harness.handler
        message_id, fields = self._stage_entry(_enforced, job, added_ago=2)

        await consumer._process_message_wrapper(self.TOPIC, message_id, fields)

        assert harness.stage.runs == 0 and harness.state(job).status is ProgressStatus.QUEUED


class TestWhatALateEventMeetsInTheHandler:
    """The rules of the record handler and the event processor that make a late run of these events harmless: they decide
    from the record as it is when the event runs, and the content is fetched then, never carried by the event."""

    INDEXED = {
        "indexingStatus": ProgressStatus.COMPLETED.value, "hasIndexedCopy": True, "virtualRecordId": "vr", "contentRev": "rev-2",
    }

    @pytest.mark.parametrize("event_type", [EventTypes.NEW_RECORD.value, EventTypes.REINDEX_RECORD.value])
    def test_a_late_new_or_unforced_reindex_event_of_an_indexed_record_is_acknowledged(self, event_type: str) -> None:
        assert already_indexed(event_type, {"recordId": "rec-1"}, self.INDEXED) is True

    def test_a_late_update_after_a_newer_update_indexed_the_same_bytes_is_skipped(self) -> None:
        """The late event fetches the content the source holds now, which is what the newer update indexed: same revision."""
        skip = EventProcessor._is_same_bytes_update(
            EventTypes.UPDATE_RECORD.value, {"recordId": "rec-1"}, self.INDEXED, "rev-2", store_only=False, is_code=False, is_sql=False,
        )
        assert skip is True

    def test_a_late_update_that_finds_other_bytes_than_the_indexed_ones_indexes_the_current_content(self) -> None:
        """Not skipped: the run that follows is over the content fetched now, so the record converges on the source."""
        skip = EventProcessor._is_same_bytes_update(
            EventTypes.UPDATE_RECORD.value, {"recordId": "rec-1"}, self.INDEXED, "rev-3", store_only=False, is_code=False, is_sql=False,
        )
        assert skip is False

    def test_a_late_forced_reindex_runs_again_as_it_was_asked_to(self) -> None:
        assert already_indexed(EventTypes.REINDEX_RECORD.value, {"recordId": "rec-1", "forceReindex": True}, self.INDEXED) is False
