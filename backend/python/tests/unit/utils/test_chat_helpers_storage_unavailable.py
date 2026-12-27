"""The answer's context reads every record again (``get_flattened_results``). Only a record the store says is gone is
skipped quietly. Any other failure to read it (storage could not say, a storage 500 such as a disk error or a missing
folder, a failed signed read, or anything else) leaves it out AND marks the run partial (the signal search uses), with
one ERROR that names the record and never carries the error's text."""

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from app.modules.retrieval import degraded_notice
from app.modules.transformers.blob_storage import (
    SignedUrlReadError,
    StorageDocumentNotFoundError,
    StorageLookupUnavailableError,
    TransientStorageError,
)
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


@pytest.mark.parametrize("error", [
    StorageLookupUnavailableError(SECRET),
    TransientStorageError(f"Failed to retrieve record from storage: status 500 {SECRET}"),
    aiohttp.ClientError(SECRET),
    SignedUrlReadError(SECRET, 403),
    RuntimeError(SECRET),
], ids=["storage-cannot-say", "storage-500", "client-error", "signed-read", "anything-else"])
@pytest.mark.asyncio
async def test_a_record_that_could_not_be_read_marks_the_context_partial_and_logs_once(error: Exception, caplog) -> None:
    records, logged, degraded = await _flatten(error, caplog)

    assert records.get("vr1") is None
    assert degraded, "the answer is marked partial, never a silent drop"
    lines = [r for r in logged if r.getMessage() == "record_fetch.unreadable"]
    assert [r.levelno for r in lines] == [logging.ERROR]
    assert log_record_fields(lines[0]).get("record_id") == "rec1"
    assert_text_free(logged, SECRET)


@pytest.mark.asyncio
async def test_a_record_the_store_says_is_gone_is_skipped_without_marking_the_context_partial(caplog) -> None:
    records, logged, degraded = await _flatten(StorageDocumentNotFoundError(SECRET), caplog)

    assert records.get("vr1") is None
    assert not degraded, "gone is an answer, not an outage"
    lines = [r for r in logged if r.getMessage() == "record_fetch.gone"]
    assert [r.levelno for r in lines] == [logging.WARNING]
    assert log_record_fields(lines[0]).get("record_id") == "rec1"
    assert_text_free(logged, SECRET)
