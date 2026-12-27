"""A parse cut by the parsing service stopping, which the client could not send again, is handed back without an attempt.

Bounded per record revision by ``PARSE_DRAIN_REQUEUE_LIMIT``; past it, or with no tracker to count with, the cut is counted
as any other failed attempt. Driven through the real service-path parse and the PostgreSQL consumer.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis
import fakeredis.aioredis
import httpx
import pytest

from app.exceptions.indexing_exceptions import IndexingError
from app.services.base_client import ServiceUnavailableError
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.fail_safe_retry_tracker import FailSafeRetryTracker
from app.services.messaging.retry_manager import RetryManager
from tests.support.parse_deliveries import drive, marked, ok, one_delivery

LOGGER = logging.getLogger("parse-drained")
CONNECT = httpx.ConnectError("refused")


def _tracker() -> RetryManager:
    return RetryManager(LOGGER, redis_client=fakeredis.aioredis.FakeRedis(server=fakeredis.FakeServer()))


def _drained_error() -> ServiceUnavailableError:
    exc = ServiceUnavailableError("ParsingService parse was cut by the service stopping twice", delivered=False)
    exc.drained = True  # set afterwards: the same build-independent error a build without the keyword can make
    return exc


@pytest.mark.asyncio
async def test_a_drained_parse_is_handed_back_without_an_attempt() -> None:
    out = await drive([[ok()]], tracker=_tracker(), parse_error=_drained_error(), max_deliveries=1)
    assert not out["failed"] and not out["indexed"]
    assert out["nacks"] == [{"delay_s": pytest.approx(out["nacks"][0]["delay_s"]), "refund": True}], out
    assert out["counted_nacks"] == 0
    # Control: the same error without the mark is a transient failure, and the attempt is counted.
    plain = ServiceUnavailableError("ParsingService is down", delivered=False)
    out = await drive([[ok()]], tracker=_tracker(), parse_error=plain, max_deliveries=1)
    assert out["nacks"] and out["nacks"][0]["refund"] is False, out


@pytest.mark.asyncio
async def test_a_drained_handback_carries_its_contract() -> None:
    from app.services.base_client import is_drained
    from app.services.parsing.handback import ParseDrained
    from app.utils.user_errors import WAITING_FOR_PARSING_CAPACITY, retry_reason

    exc = await one_delivery([marked(), marked()], tracker=_tracker())
    assert isinstance(exc, ParseDrained) and isinstance(exc, RequeueWithoutAttempt) and isinstance(exc, IndexingError)
    assert exc.counts_toward_backstop is True and exc.pauses_consumer is False
    assert exc.give_up_label
    assert RequeueWithoutAttempt().queued_reason is None
    assert exc.queued_reason == WAITING_FOR_PARSING_CAPACITY
    # What the record handler's QUEUED write stores for it.
    assert retry_reason(exc) == WAITING_FOR_PARSING_CAPACITY
    assert is_drained(exc)
    # The Redis Streams and Kafka consumers hand a RequeueWithoutAttempt back before they count a failure: they
    # catch that base class (ParseDrained is one), not an exception type of their own.
    import inspect

    import app.services.messaging.kafka.consumer.indexing_consumer as kafka_mod
    import app.services.messaging.redis_streams.indexing_consumer as redis_mod

    for module in (kafka_mod, redis_mod):
        assert "except concurrency.RequeueWithoutAttempt" in inspect.getsource(module)


@pytest.mark.asyncio
async def test_two_marked_drains_wait_briefly() -> None:
    exc = await one_delivery([marked(), marked()], tracker=_tracker())
    assert exc.delay_s == 5.0 and exc.sends == 2


@pytest.mark.asyncio
async def test_refused_connections_after_a_mark_wait_longer() -> None:
    exc = await one_delivery([marked(), CONNECT, CONNECT], tracker=_tracker())
    assert exc.delay_s == 30.0 and exc.sends == 3


@pytest.mark.asyncio
async def test_one_refused_connection_after_a_mark_waits_longer() -> None:
    """A mark, one refused connection, and a budget that cannot fit another send: exactly two requests."""
    marked_now = marked()
    marked_now.headers["Retry-After"] = "0"
    # The client reads elapsed time from its own clock; frozen, the budget arithmetic is exact: the first resend fits
    # (0 + 5.0 <= 5.2) and the next (0.3 + 5.0 > 5.2) does not, however long the worker is paused.
    with patch("app.services.base_client.time", MagicMock(monotonic=lambda: 100.0)):
        exc = await one_delivery(
            [marked_now, CONNECT], tracker=_tracker(), client_kwargs={"read_timeout": 5.0, "retry_delay": 0.3}, record_budget=5.2,
        )
    assert exc.sends == 2 and exc.delay_s == 30.0


@pytest.mark.asyncio
async def test_a_marked_answer_last_waits_briefly() -> None:
    from app.services.parsing.handback import ParseDrained

    # (i) a refused connection, then two marks: the mark is last. (ii) a mark, a refusal, a mark.
    for outcomes in ([CONNECT, marked(), marked()], [marked(), CONNECT, marked()]):
        exc = await one_delivery(outcomes, tracker=_tracker())
        assert isinstance(exc, ParseDrained) and exc.delay_s == 5.0, outcomes
        assert exc.sends == 3
        assert exc.__cause__.__cause__ is None, "the raises after a marked answer carry no cause"
    # (iii) the refusal case wrapped by something else on the way up: the drained error's own cause is read.
    drained = ServiceUnavailableError("down after a mark", delivered=False, drained=True)
    drained.__cause__ = CONNECT
    try:
        raise IndexingError("wrapped") from drained
    except IndexingError as wrapped:
        exc = await one_delivery([ok()], tracker=_tracker(), parse_error=wrapped)
    assert isinstance(exc, ParseDrained) and exc.delay_s == 30.0


@pytest.mark.asyncio
async def test_drained_requeues_are_capped_per_record_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PARSE_DRAIN_REQUEUE_LIMIT", "3")
    # Every delivery is marked twice: three hand-backs, then the cut is counted, three attempts, FAILED.
    out = await drive([[marked(), marked()]], tracker=_tracker())
    refunds = [n["refund"] for n in out["nacks"]]
    assert refunds[:3] == [True, True, True], out
    assert out["failed"]
    assert out["total_sends"] == 12, out  # 6 deliveries of 2 sends
    assert out["deliveries"] == 6

    # A new revision of the file starts at zero.
    tracker = _tracker()
    await drive([[marked(), marked()]], tracker=tracker, file_content=b"%PDF-one")
    out = await drive([[marked(), marked()]], tracker=tracker, file_content=b"%PDF-two", max_deliveries=3)
    assert [n["refund"] for n in out["nacks"]] == [True, True, True]

    # No tracker: counted at once. A tracker that raises: counted.
    out = await drive([[marked(), marked()]], tracker=None, max_deliveries=1)
    assert out["nacks"][0]["refund"] is False
    broken = MagicMock(increment_and_check=AsyncMock(side_effect=RuntimeError("store down")))
    out = await drive([[marked(), marked()]], tracker=broken, max_deliveries=1)
    assert out["nacks"][0]["refund"] is False

    # The fail-safe tracker over a store that is down counts in this process: 3 uncounted, then counted.
    inner = MagicMock()
    inner.increment_and_check = AsyncMock(side_effect=RuntimeError("store down"))
    inner.get_count = AsyncMock(side_effect=RuntimeError("store down"))
    failing = FailSafeRetryTracker(inner, LOGGER, ttl_seconds=3600)
    out = await drive([[marked(), marked()]], tracker=failing, max_deliveries=4)
    assert [n["refund"] for n in out["nacks"]] == [True, True, True, False]


@pytest.mark.asyncio
async def test_the_cap_is_per_source_revision_when_the_bytes_sent_are_the_same(monkeypatch: pytest.MonkeyPatch) -> None:
    """A long .log or .cfg is sent capped (head and tail): two source revisions that differ only in the lines the cap
    left out send the same bytes, and each keeps its own count."""
    monkeypatch.setenv("PARSE_DRAIN_REQUEUE_LIMIT", "3")
    tracker = _tracker()
    capped = b"first lines ... last lines"
    out = await drive([[marked(), marked()]], tracker=tracker, file_content=capped, content_rev="rev-one")
    assert out["failed"]
    out = await drive([[marked(), marked()]], tracker=tracker, file_content=capped, content_rev="rev-two", max_deliveries=3)
    assert [n["refund"] for n in out["nacks"]] == [True, True, True], out


@pytest.mark.asyncio
async def test_a_counter_that_fails_is_logged_as_a_text_free_failure_and_the_cut_is_counted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Kills: a plain warning with the record id in its message and no failure fields.
    from tests.support.log_capture import failure_line

    class _Broken:
        async def increment_and_check(self, key: str, limit: int) -> tuple[int, bool]:
            raise ConnectionError("redis down SENTINEL-secret")

    with caplog.at_level(logging.INFO):
        exc = await one_delivery([marked(), marked()], tracker=_Broken())
    assert not isinstance(exc, RequeueWithoutAttempt)  # counted as an attempt, as before
    fields = failure_line(caplog.records, "index.parse_drain_count_failed", "unavailable", logging.WARNING, "SENTINEL-secret")
    assert fields.get("record_id") == "r1"


@pytest.mark.asyncio
async def test_an_exhausted_limit_is_logged_with_its_values_as_fields(caplog: pytest.LogCaptureFixture) -> None:
    from app.utils.logger import log_record_fields

    tracker = _tracker()
    with caplog.at_level(logging.INFO):
        for _ in range(4):
            await one_delivery([marked(), marked()], tracker=tracker)
    lines = [r for r in caplog.records if r.getMessage() == "index.parse_drain_limit_reached"]
    assert len(lines) == 1
    assert log_record_fields(lines[0]).get("record_id") == "r1" and log_record_fields(lines[0]).get("count") == 4
