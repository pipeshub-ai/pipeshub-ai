"""EventProcessor.admit_paid_work: asked once a record is known to need parsing, before the attempt's
IN_PROGRESS write, so an override can fail the record there with its own sentence."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config.constants.arangodb import ExtensionTypes, ProgressStatus
from app.events.events import DedupDecision
from tests.unit.events.test_events import (
    IndexingEvent,
    _drain,
    _make_event_payload,
    _make_event_processor,
    _mock_processor_gen,
)


def _dedup(skip: bool) -> DedupDecision:
    return DedupDecision(virtual_record_id=None, skip_indexing=skip)


@pytest.mark.asyncio
async def test_every_record_is_admitted_by_default() -> None:
    ep, _, _, _ = _make_event_processor()
    assert await ep.admit_paid_work({"_key": "rec-1"}, "newRecord") is None


@pytest.mark.asyncio
async def test_a_record_to_parse_is_asked_about_with_its_record_and_event() -> None:
    ep, _, processor, gp = _make_event_processor()
    gp.get_document.return_value = {"_key": "rec-1", "recordType": "FILE"}
    processor.process_docx_document = MagicMock(side_effect=_mock_processor_gen)

    with patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock, return_value=_dedup(False)), \
         patch.object(ep, "admit_paid_work", new_callable=AsyncMock, return_value=None) as admit:
        await _drain(ep.on_event(_make_event_payload(extension=ExtensionTypes.DOCX.value, event_type="reindexRecord")))

    admit.assert_awaited_once()
    doc, event_type = admit.await_args.args
    assert doc["_key"] == "rec-1"
    assert event_type == "reindexRecord"
    processor.process_docx_document.assert_called_once()


_REFUSAL = "No credits left, so this file was not indexed."


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_reason", [None, "An earlier failure."])
async def test_a_refusal_fails_the_record_with_its_sentence_before_the_attempt_starts(previous_reason: str | None) -> None:
    ep, _, processor, gp = _make_event_processor()
    gp.get_document.return_value = {"_key": "rec-1", "recordType": "FILE", "reason": previous_reason}
    processor.process_docx_document = MagicMock(side_effect=_mock_processor_gen)

    with patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock, return_value=_dedup(False)), \
         patch.object(ep, "admit_paid_work", new=AsyncMock(return_value=_REFUSAL)), \
         patch.object(ep, "update_record_fields", new_callable=AsyncMock, return_value=True) as upd:
        events = await _drain(ep.on_event(_make_event_payload(extension=ExtensionTypes.DOCX.value)))

    # Settled, not raised: both completion events, so the message is acked once and not retried.
    assert [e.event for e in events] == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
    processor.process_docx_document.assert_not_called()
    writes = [c.args[1] for c in upd.call_args_list]
    assert not any(w.get("indexingStatus") == ProgressStatus.IN_PROGRESS.value for w in writes)
    # The last write is the refusal: FAILED with the override's own sentence, whatever reason the record had.
    assert writes[-1]["indexingStatus"] == ProgressStatus.FAILED.value
    assert writes[-1]["reason"] == _REFUSAL


@pytest.mark.asyncio
async def test_a_duplicate_needs_no_admission() -> None:
    ep, _, _, gp = _make_event_processor()
    gp.get_document.return_value = {"_key": "rec-1", "recordType": "FILE"}

    with patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock, return_value=_dedup(True)), \
         patch.object(ep, "admit_paid_work", new=AsyncMock(return_value=_REFUSAL)) as admit:
        await _drain(ep.on_event(_make_event_payload(extension=ExtensionTypes.DOCX.value)))

    admit.assert_not_awaited()
