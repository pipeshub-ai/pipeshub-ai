"""A file the connector refuses to stream for its size (413) is not a failed record.

In the torvalds/linux run 15 generated AMD ``*_sh_mask.h`` headers over the GitHub connector's 5 MB content limit had no
size on their record, so the limit was met only at download: the connector answered 413 (``repos._oversized``) and the
handler marked each record FAILED (``error_class=bad_request``). The same file with its size known at sync is
``AUTO_INDEX_OFF`` with a reason; a size learnt at download must not turn it into an error. Every other stream failure
still reaches the rate-limit deferral: the 413 is handled inside the same ``except``, not before it.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.services.messaging.kafka.handlers.record import RecordEventHandler
from app.utils.api_call import ApiCallError
from app.utils.user_errors import SOURCE_FILE_TOO_LARGE
from tests.unit.modules.parsers.real_files.new_type_harness import handler_run

_NAME = "nbio_7_11_0_sh_mask.h"
_PATH = f"drivers/gpu/drm/amd/include/asic_reg/nbio/{_NAME}"
_REASON = "File is 9000000 bytes, above the 5242880-byte content-indexing limit; metadata synced, content not indexed"


async def _stream_fails_with(error: Exception) -> dict:
    with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock, side_effect=error), \
         patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock, return_value="t"):
        record, _ = await handler_run("h", "text/plain", b"", name=_NAME, signed_url_fails=True, attempt_final=True)
    return record


async def test_a_413_from_the_connector_stream_is_not_a_failure() -> None:
    record = await _stream_fails_with(ApiCallError(f"API call failed with status 413: {_PATH}", status_code=413, source_reason=_REASON))
    assert record["indexingStatus"] == "AUTO_INDEX_OFF", record.get("reason")
    assert record["reason"] == _REASON  # the connector's own words, as the sync would have stored them
    assert record["extractionStatus"] == "NOT_STARTED"


async def test_a_413_without_a_reason_of_its_own_gets_a_fixed_one_never_the_error_text() -> None:
    record = await _stream_fails_with(ApiCallError(f"API call to http://connector.invalid failed with status 413: {_PATH}", status_code=413))
    assert record["indexingStatus"] == "AUTO_INDEX_OFF"
    assert record["reason"] == SOURCE_FILE_TOO_LARGE
    assert _PATH not in record["reason"]


async def test_a_429_from_the_connector_stream_still_goes_to_the_rate_limit_deferral() -> None:
    limited = ApiCallError("API call failed with status 429", status_code=429, retry_after_seconds=30.0)
    with patch.object(RecordEventHandler, "_defer_rate_limited_record", new_callable=AsyncMock, return_value=True) as defer:
        record = await _stream_fails_with(limited)
    defer.assert_awaited_once()
    assert defer.await_args.args[0] is limited
    assert record["indexingStatus"] != "AUTO_INDEX_OFF"


@pytest.mark.parametrize(("status", "store_only"), [("AUTO_INDEX_OFF", True), ("QUEUED", False)])
async def test_a_413_during_a_parse_now_ends_the_readers_wait(status: str, store_only: bool) -> None:
    """A reader waiting on the parse-now marker is told the content cannot be had (FILE_TYPE_NOT_SUPPORTED, a permanent
    outcome like an unreadable type), with the connector's reason: AUTO_INDEX_OFF alone says nothing to the marker."""
    from tests.unit.services.messaging.test_record_handler_parse_now import (
        DRAINED,
        Harness,
        _payload,
        _record,
    )

    harness = Harness(_record(indexingStatus=status))
    events = await harness.run(_payload(), download_error=ApiCallError("status 413", status_code=413, source_reason=_REASON))
    assert events[-2:] == DRAINED
    writes = harness.writes()
    assert writes[-1]["parseNowStatus"] == "FILE_TYPE_NOT_SUPPORTED"
    assert writes[-1]["parseNowReason"] == _REASON
    statuses = [w["indexingStatus"] for w in writes if "indexingStatus" in w]
    if store_only:
        assert statuses == [], "a store-only run leaves the record's own status alone"
    else:
        assert statuses[-1] == "AUTO_INDEX_OFF"
