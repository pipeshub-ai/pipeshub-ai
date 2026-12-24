"""The answer's context reads every record again (``get_flattened_results``). A record whose storage cannot say whether
its stored text exists is unknown, not gone: it is left out, the run is marked incomplete (the signal search uses), and
one ERROR names it without the error's text. Any other failure keeps its handling, also without the error's text."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.retrieval import degraded_notice
from app.modules.transformers.blob_storage import StorageLookupUnavailableError
from app.utils import chat_helpers
from tests.support.log_capture import assert_text_free, log_record_fields

SECRET = "chat-ctx-secret-mapping-text"
HITS = [{"score": 0.9, "content": "c", "citationType": "vectordb|document",
         "metadata": {"virtualRecordId": "vr1", "orgId": "o1", "isBlockGroup": True, "recordId": "rec1"}}]


async def _flatten(error: Exception, caplog: pytest.LogCaptureFixture) -> tuple[dict, list[logging.LogRecord], bool]:
    records: dict = {}
    with degraded_notice.tracking(), \
            patch.object(chat_helpers, "get_record", new=AsyncMock(side_effect=error)), \
            caplog.at_level(logging.DEBUG):
        await chat_helpers.get_flattened_results(HITS, MagicMock(), "o1", False, records, {"vr1": {"_key": "rec1"}})
        degraded = degraded_notice.was_degraded()
    return records, list(caplog.records), degraded


@pytest.mark.asyncio
async def test_a_record_whose_storage_cannot_say_marks_the_context_incomplete_and_logs_once(caplog) -> None:
    records, logged, degraded = await _flatten(StorageLookupUnavailableError(SECRET), caplog)

    assert records.get("vr1") is None
    assert degraded, "the answer is marked incomplete, never a silent drop"
    lines = [r for r in logged if r.getMessage() == "record_fetch.storage_unavailable"]
    assert [r.levelno for r in lines] == [logging.ERROR]
    assert log_record_fields(lines[0]).get("record_id") == "rec1"
    assert_text_free(logged, SECRET)


@pytest.mark.asyncio
async def test_any_other_fetch_failure_is_skipped_as_before_without_the_error_text(caplog) -> None:
    records, logged, degraded = await _flatten(RuntimeError(SECRET), caplog)

    assert records.get("vr1") is None
    assert not degraded
    lines = [r for r in logged if r.getMessage() == "record_fetch.skipped"]
    assert [r.levelno for r in lines] == [logging.WARNING]
    assert log_record_fields(lines[0]).get("record_id") == "rec1"
    assert_text_free(logged, SECRET)
