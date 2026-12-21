"""A download from the connector that stalls is handed back to try later, not counted as a failed attempt.

The indexer's download had only aiohttp's 300 s overall limit, retried three times: about 911 s per attempt, and a large
file from a slow but steady source could never finish. A stall now ends the call at once (no retries seconds apart)
and the record waits before it is tried again; a reader waiting on it still gets the ordinary failure.
"""
from __future__ import annotations

import pytest

from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.download_stall import (
    DOWNLOAD_STALL_REQUEUE_DELAY_S,
    DownloadStalledRequeue,
)
from app.utils.api_call import ApiCallTimedOut


async def test_a_stalled_download_is_handed_back_with_a_delay_and_no_attempt_counted() -> None:
    from tests.unit.services.messaging.test_connector_stream_too_large import (
        _twin_stream_fails_with,
    )

    stalled = ApiCallTimedOut("API call to http://connector.invalid timed out: SocketTimeoutError")
    rows, raised = await _twin_stream_fails_with(stalled, "QUEUED", "NOT_STARTED", final=True)
    assert isinstance(raised, DownloadStalledRequeue), raised
    assert isinstance(raised, RequeueWithoutAttempt)
    assert raised.delay_s == DOWNLOAD_STALL_REQUEUE_DELAY_S
    assert raised.counts_toward_backstop, "a source that never answers still ends the record"
    assert not raised.pauses_consumer, "one record's wait does not stop the others"
    assert raised.__cause__ is stalled
    assert rows["r1"]["indexingStatus"] != "FAILED", "even on what would be its last attempt, the record is not failed"


async def test_a_stalled_download_for_a_waiting_reader_is_not_handed_back() -> None:
    from tests.unit.services.messaging.test_record_handler_parse_now import (
        Harness,
        _record,
    )

    harness = Harness(_record())
    with pytest.raises(Exception, match="timed out") as raised:
        await harness.run(download_error=ApiCallTimedOut("timed out"))
    assert not isinstance(raised.value, RequeueWithoutAttempt), "a reader gets the ordinary retry, not a wait of minutes"
