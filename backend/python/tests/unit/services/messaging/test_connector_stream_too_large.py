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

from app.services.messaging.error_classifier import (
    MessageErrorClassifier,
    MessageErrorType,
)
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


async def _twin_stream_fails_with(
    error: Exception, twin_index: str, twin_extraction: str, *, final: bool, lose_refusal: bool = False,
) -> tuple[dict, Exception | None]:
    """One delivery of a record (``r1``) that has a QUEUED copy, through the connector stream (no signed URL).
    ``lose_refusal``: the graph does not store the refusal's write (AUTO_INDEX_OFF, or a resumed enrichment's end)."""
    from tests.unit.services.messaging.test_record_handler import (
        TestReleasingQueuedCopies,
        _collect_events,
        _make_handler,
    )

    handler = _make_handler()
    rows, _state = TestReleasingQueuedCopies._graph(handler, twin_extraction, connector={"isActive": True})
    rows["r1"]["indexingStatus"] = twin_index
    if lose_refusal:
        gp = handler.event_processor.graph_provider
        update = gp.update_node.side_effect

        async def lose_the_refusal(doc_id, collection, fields):  # noqa: ANN202
            refusal = fields.get("indexingStatus") == "AUTO_INDEX_OFF" or fields.get("reason") == _REASON
            return False if refusal else await update(doc_id, collection, fields)

        gp.update_node = AsyncMock(side_effect=lose_the_refusal)
    endpoints = {"connectors": {"endpoint": "http://connector.invalid"}}
    handler.config_service.get_config = AsyncMock(side_effect=lambda key, *_a, **_k: endpoints if "endpoints" in key else None)
    raised: Exception | None = None
    with patch("app.services.messaging.kafka.handlers.record.make_api_call", new_callable=AsyncMock, side_effect=error), \
         patch("app.services.messaging.kafka.handlers.record.generate_jwt", new_callable=AsyncMock, return_value="t"):
        try:
            await _collect_events(handler, "newRecord", {**TestReleasingQueuedCopies._PAYLOAD, "is_final_failure": final})
        except Exception as exc:
            raised = exc
    return rows, raised


async def test_a_413_during_a_resumed_enrichment_keeps_the_record_searchable_and_releases_its_copies() -> None:
    """Indexed, enrichment cut short: the resumed delivery meets the 413. The index stays COMPLETED (its vectors are intact),
    the enrichment ends, and the copies parked behind it are released, as a resumed enrichment that ends any other way."""
    rows, raised = await _twin_stream_fails_with(
        ApiCallError("status 413", status_code=413, source_reason=_REASON), "COMPLETED", "IN_PROGRESS", final=False,
    )
    assert raised is None
    assert rows["r1"]["indexingStatus"] == "COMPLETED", "still searchable"
    assert rows["r1"]["extractionStatus"] == "NOT_STARTED"
    assert rows["r1"]["reason"] == _REASON
    assert rows["copy"]["indexingStatus"] == "COMPLETED", "the copies parked behind it are released"


@pytest.mark.parametrize(("twin_index", "twin_extraction"), [("QUEUED", "NOT_STARTED"), ("COMPLETED", "IN_PROGRESS")])
async def test_a_413_whose_status_write_is_lost_fails_the_attempt_for_a_retry(twin_index: str, twin_extraction: str) -> None:
    """The graph lost the write (the provider's non-raising read answered None), for a first indexing or a resumed
    enrichment: the delivery is retried, never reported as done with the record still waiting and no reason on it."""
    from app.exceptions.indexing_exceptions import IndexingError

    rows, raised = await _twin_stream_fails_with(
        ApiCallError("status 413", status_code=413, source_reason=_REASON), twin_index, twin_extraction, final=False,
        lose_refusal=True,
    )
    assert isinstance(raised, IndexingError), raised
    # retried: not read as the 413's terminal 4xx
    assert MessageErrorClassifier.classify_by_exception(raised) == MessageErrorType.TRANSIENT
    assert rows["r1"]["indexingStatus"] == ("COMPLETED" if twin_index == "COMPLETED" else "QUEUED")
    assert rows["r1"].get("reason") != _REASON
    assert rows["copy"]["indexingStatus"] == "QUEUED", "nothing released: the redelivery does it"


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
