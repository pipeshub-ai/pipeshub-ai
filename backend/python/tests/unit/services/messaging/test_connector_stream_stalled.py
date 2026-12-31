"""A download from the connector that stalls is handed back to try later, not counted as a failed attempt.

The indexer's download had only aiohttp's 300 s overall limit, retried three times: about 911 s per attempt, and a large
file from a slow but steady source could never finish. A stall now ends the call at once (no retries seconds apart)
and the record waits before it is tried again; a reader waiting on it still gets the ordinary failure.
"""
from __future__ import annotations

import asyncio

import pytest

from app.services.messaging import record_budget
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.download_stall import (
    DOWNLOAD_STALL_REQUEUE_DELAY_S,
    DownloadStalledRequeue,
    first_answer_wait_s,
)
from app.utils.api_call import ApiCallTimedOut


async def test_a_stalled_download_is_handed_back_with_a_delay_and_no_attempt_counted() -> None:
    from tests.unit.services.messaging.test_connector_stream_too_large import (
        _twin_stream_fails_with,
    )

    stalled = ApiCallTimedOut("API call to http://connector.invalid timed out: SocketTimeoutError", retryable=False)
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
        await harness.run(download_error=ApiCallTimedOut("timed out", retryable=False))
    assert not isinstance(raised.value, RequeueWithoutAttempt), "a reader gets the ordinary retry, not a wait of minutes"


async def test_the_handler_gives_the_connector_the_longer_wait_for_its_first_answer() -> None:
    """A connector that reads a whole page at the source's pace sends nothing for many minutes: that is not a stall."""
    from unittest.mock import AsyncMock, patch

    from tests.unit.modules.parsers.real_files.new_type_harness import handler_run

    module = "app.services.messaging.kafka.handlers.record"
    body = {"is_json": False, "data": b"text"}
    with patch(f"{module}.make_api_call", new_callable=AsyncMock, return_value=body) as call, \
         patch(f"{module}.generate_jwt", new_callable=AsyncMock, return_value="t"):
        await handler_run("txt", "text/plain", b"text", name="a.txt", signed_url_fails=True)
    call.assert_awaited_once()
    assert call.await_args.kwargs["first_answer_s"] is first_answer_wait_s
    assert call.await_args.kwargs["wait_longer"] is not None, "and it is asked before the read limit is passed"


@pytest.mark.parametrize(("budget", "wait"), [("1800", 1200.0), ("7200", 1200.0), ("900", 600.0)])
def test_the_first_answer_wait_stays_inside_the_records_budget(monkeypatch, budget: str, wait: float) -> None:
    """Past the budget a silent source would be a counted failure instead of a hand-back."""
    monkeypatch.setenv("RECORD_PROCESSING_TIMEOUT", budget)
    assert first_answer_wait_s() == wait


@pytest.mark.parametrize("kind", ["kafka", "redis"])
async def test_a_source_that_never_answers_ends_with_the_stall_reason_on_kafka_and_redis(kind: str) -> None:
    """At the delivery backstop the record is given up on with the stall's own reason, as on PostgreSQL, not the
    generic one: the person reading the failed record learns its source stopped sending it."""
    from unittest.mock import AsyncMock

    from tests.support.broker_consumers import (
        body,
        kafka_consumer,
        kafka_record,
        redis_consumer,
    )

    async def handler(_message):  # noqa: ANN202
        raise DownloadStalledRequeue("r1: the download from the connector stalled")
        yield  # pragma: no cover

    if kind == "kafka":
        consumer, _ = kafka_consumer()
        consumer.running = True
        consumer._IndexingKafkaConsumer__abandon_message = AsyncMock()  # type: ignore[attr-defined]
        abandon = consumer._IndexingKafkaConsumer__abandon_message  # type: ignore[attr-defined]
    else:
        consumer, _ = redis_consumer()
        consumer._abandon_message = AsyncMock()  # type: ignore[method-assign]
        abandon = consumer._abandon_message
    consumer._requeue_message = AsyncMock()  # type: ignore[method-assign]
    consumer.message_handler = handler  # type: ignore[assignment]
    manager = AsyncMock()
    manager.increment_and_check.return_value = (1, False)
    manager.unfinished_attempts.return_value = 0
    manager.start_attempt.return_value = 0
    manager.get_retry_count.return_value = 0
    manager.record_delivery.return_value = 10_000  # past any backstop
    consumer.retry_manager = manager

    if kind == "kafka":
        await consumer._IndexingKafkaConsumer__process_message_wrapper(kafka_record(1, body("r1")))  # type: ignore[attr-defined]
    else:
        await consumer._process_message_wrapper("t", "1-0", {"value": body("r1")})

    abandon.assert_awaited_once()
    assert abandon.await_args.kwargs["user_reason"] == DownloadStalledRequeue.give_up_user_reason
    consumer._requeue_message.assert_not_awaited()
    manager.increment_and_check.assert_not_awaited()


async def test_the_first_answer_wait_counts_what_an_earlier_download_used(monkeypatch) -> None:
    """Failed signed links run under the same budget before the connector is asked."""
    monkeypatch.setenv("RECORD_PROCESSING_TIMEOUT", "1800")
    loop = asyncio.get_running_loop()
    async with asyncio.timeout_at(loop.time() + 600) as left, record_budget.armed(left, 1800.0):
        assert 390 < first_answer_wait_s() <= 400


@pytest.mark.parametrize("waiting", [False, True])
async def test_padding_is_asked_for_only_when_no_reader_waits(waiting: bool) -> None:
    """A padded download may take 20 minutes: a waiting reader keeps the short limit."""
    from tests.unit.services.messaging.test_record_handler_parse_now import (
        Harness,
        _payload,
        _record,
    )

    harness = Harness(_record())
    await harness.run(_payload() if waiting else _payload(parseNow=False, forceReindex=True))
    route = harness.download.await_args.kwargs["route"]
    assert route.endswith("/api/v1/internal/stream/record/rec-1" + ("" if waiting else "?allowPadding=true"))
