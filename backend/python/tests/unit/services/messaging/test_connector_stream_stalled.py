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
