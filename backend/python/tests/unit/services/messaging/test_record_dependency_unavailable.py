"""A parsing service that is unavailable pauses the record; it never spends an attempt of it, never fails it.

A parsing pool that was away for a few minutes opened the indexer's circuit; each record then failed fast, and three of those
in about three minutes dead-lettered it FAILED, though nothing was sent for it (324 of 400 records in one run). The same
for a 424 ``PARSE_BACKPRESSURE`` and a 429 that outlasted the client's wait. They now hand the record back with the backoff and
the wall-time bound of a model provider's refusal. A failure that may be the record's own stays a counted one.
"""

from __future__ import annotations

import logging

import pytest

from app.exceptions.indexing_exceptions import DependencyUnavailableTooLongError
from app.services.base_client import (
    ServiceBackpressureError,
    ServiceCallError,
    ServiceUnavailableError,
)
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.dependency_outage import DependencyUnavailableRequeue
from app.services.parsing.client import ParsingClientError
from app.services.parsing.interface import ParseErrorCode
from tests.support.record_event_harness import Harness
from tests.support.record_event_harness import make_payload as _payload
from tests.support.record_event_harness import make_record as _record


def _breaker_open() -> Exception:
    return ServiceUnavailableError(
        "Parsing service circuit breaker is open; failing fast", status_code=503, service_name="ParsingService", delivered=False
    )


def _backpressure_424() -> Exception:
    return ParsingClientError(ParseErrorCode.PARSE_BACKPRESSURE, "The workspace's AI settings could not be read", {"reason": "ai_settings_unavailable"}, waits_for_service=True)


def _backpressure_429() -> Exception:
    error = ParsingClientError(ParseErrorCode.PARSE_BACKPRESSURE, "busy", {"retry_after": 5.0}, waits_for_service=True)
    error.__cause__ = ServiceBackpressureError("busy", retry_after=5.0, service_name="ParsingService")
    return error


def _nearly_six_hours_ago() -> int:
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    return get_epoch_timestamp_in_ms() - int(5.99 * 3_600_000)


OUTAGES = [_breaker_open, _backpressure_424, _backpressure_429]
IDS = ["breaker_open", "424_backpressure", "429_backpressure"]


@pytest.fixture(autouse=True)
def _deferral_fields_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")


@pytest.mark.parametrize("make", OUTAGES, ids=IDS)
@pytest.mark.parametrize("final", [False, True])
async def test_an_unavailable_parsing_service_hands_the_record_back_even_on_its_last_attempt(make, final: bool) -> None:
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = make()
    with pytest.raises(DependencyUnavailableRequeue) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=final))
    assert isinstance(raised.value, RequeueWithoutAttempt) and raised.value.delay_s >= 30.0
    assert raised.value.counts_toward_backstop is False and raised.value.pauses_consumer is False
    assert all(write.get("indexingStatus") != "FAILED" for write in harness.writes())
    assert raised.value.requeue_payload["dependencyOutageSinceMs"] > 0, "the outage's start travels with the message: it bounds the wait"
    assert all("rateLimitedSinceMs" not in write for write in harness.writes()), "the provider's clock is not shared"


@pytest.mark.parametrize("make", OUTAGES, ids=IDS)
async def test_the_record_waits_in_the_queue_and_says_what_for(make) -> None:
    from app.services.parsing.outage import dependency_outage

    expected = dependency_outage(make()).reason
    harness = Harness(_record(indexingStatus="IN_PROGRESS", processingStartedAt=1))
    harness.fail_with = make()
    with pytest.raises(DependencyUnavailableRequeue):
        await harness.run(_payload(parseNow=False, is_final_failure=True))
    queued = [w for w in harness.writes() if w.get("indexingStatus") == "QUEUED"]
    assert queued and queued[-1].get("reason") == expected


@pytest.mark.parametrize(
    "error",
    [
        ParsingClientError(ParseErrorCode.PARSE_FAILED, "bad file"),
        ParsingClientError(ParseErrorCode.PARSE_BACKPRESSURE, "model", {"sent": True}),
        ServiceUnavailableError("Docling open", delivered=False, service_name="ExtractionService"),
        ServiceUnavailableError("the service answered 503", status_code=503, service_name="ParsingService"),
        ServiceCallError("Server disconnected without sending a response"),
        ServiceBackpressureError("busy", retry_after=5.0, delivered=True, service_name="ParsingService"),
    ],
    ids=["parse_failed", "424_sent", "other_service", "503_delivered", "connection_reset", "429_after_a_send"],
)
@pytest.mark.parametrize("final", [False, True])
async def test_a_failure_that_may_be_the_records_own_is_not_an_outage(error: Exception, final: bool) -> None:
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = error
    with pytest.raises(Exception) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=final))
    assert not isinstance(raised.value, RequeueWithoutAttempt)


async def test_a_wrapped_outage_is_found() -> None:
    from app.exceptions.indexing_exceptions import DocumentProcessingError

    harness = Harness(_record(indexingStatus="QUEUED"))
    wrapped = DocumentProcessingError("could not parse")
    wrapped.__cause__ = _breaker_open()
    harness.fail_with = wrapped
    with pytest.raises(DependencyUnavailableRequeue):
        await harness.run(_payload(parseNow=False, is_final_failure=True))


@pytest.mark.parametrize(("waited_s", "level"), [(10.0, logging.INFO), (3600.0, logging.WARNING)])
async def test_a_long_outage_is_visible_in_the_log(waited_s: float, level: int, caplog: pytest.LogCaptureFixture) -> None:
    """Every hand-back says how long the record has waited and for how long it waits next; from 15 minutes it is a warning."""
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    since = get_epoch_timestamp_in_ms() - int(waited_s * 1000)
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = _breaker_open()
    harness.handler.logger = logging.getLogger("dependency-outage-test")
    with caplog.at_level(logging.DEBUG, logger="dependency-outage-test"), pytest.raises(DependencyUnavailableRequeue):
        await harness.run(_payload(parseNow=False, is_final_failure=False, dependencyOutageSinceMs=since))
    lines = [r for r in caplog.records if r.getMessage() == "index.dependency_unavailable"]
    assert len(lines) == 1 and lines[0].levelno == level
    fields = lines[0].__dict__
    assert fields["dependency"] == "parsing_service" and fields["record_id"] == "rec-1"
    assert abs(fields["waited_s"] - waited_s) <= 5 and fields["next_wait_s"] >= 30
    assert fields["cause_type"] == "ServiceUnavailableError"


@pytest.mark.parametrize("make", OUTAGES, ids=IDS)
async def test_a_wait_past_the_limit_fails_the_record_with_a_message_that_names_the_outage(make) -> None:
    """On the first delivery past the bound, whatever the cause: a 424 or 429 in the chain must not read as a transient failure."""
    from app.services.messaging.error_classifier import (
        MessageErrorClassifier,
        MessageErrorType,
    )

    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = make()
    with pytest.raises(DependencyUnavailableTooLongError) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=False, dependencyOutageSinceMs=_nearly_six_hours_ago()))
    assert "parsing service" in str(raised.value).lower() and "Reindex" in str(raised.value)
    assert MessageErrorClassifier.classify_by_exception(raised.value) == MessageErrorType.TERMINAL
    raised.value.__cause__ = make()
    assert MessageErrorClassifier.classify_by_exception(raised.value) == MessageErrorType.TERMINAL
    assert any(w.get("indexingStatus") == "FAILED" for w in harness.writes())


@pytest.mark.parametrize("fields_on", ["true", "false"])
async def test_the_bound_does_not_need_the_deferral_fields_or_a_successful_write(fields_on: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The outage's start is in the message: with the fields off, or the store down, the hand-back is made and still bounded."""
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", fields_on)
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.graph.update_node.side_effect = RuntimeError("store down")
    harness.fail_with = _breaker_open()
    with pytest.raises(DependencyUnavailableRequeue) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=True))
    assert raised.value.counts_toward_backstop is False and raised.value.requeue_payload["dependencyOutageSinceMs"] > 0
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.graph.update_node.side_effect = RuntimeError("store down")
    harness.fail_with = _breaker_open()
    with pytest.raises(DependencyUnavailableTooLongError):
        await harness.run(_payload(parseNow=False, is_final_failure=False, dependencyOutageSinceMs=_nearly_six_hours_ago()))


async def test_a_record_still_queued_shows_what_it_waits_for_and_when_it_was_queued() -> None:
    from app.utils.user_errors import WAITING_FOR_AI_SETTINGS

    harness = Harness(_record(indexingStatus="QUEUED", queuedAtTimestamp=1))
    harness.fail_with = _backpressure_424()
    with pytest.raises(DependencyUnavailableRequeue):
        await harness.run(_payload(parseNow=False, is_final_failure=True))
    calls = harness.graph.update_node_fields_if_match.await_args_list
    assert len(calls) == 1
    key, collection, updates, expected = calls[0].args
    assert updates["reason"] == WAITING_FOR_AI_SETTINGS and updates["queuedAtTimestamp"] > 1
    assert expected == {"indexingStatus": "QUEUED"}, "written only while the record is still queued"


async def test_a_redelivery_that_changes_nothing_writes_nothing() -> None:
    from app.services.parsing.outage import dependency_outage

    harness = Harness(_record(indexingStatus="QUEUED", reason=dependency_outage(_backpressure_424()).reason))
    harness.fail_with = _backpressure_424()
    with pytest.raises(DependencyUnavailableRequeue):
        await harness.run(_payload(parseNow=False, is_final_failure=True))
    harness.graph.update_node_fields_if_match.assert_not_awaited()
    assert all("reason" not in write and "queuedAtTimestamp" not in write for write in harness.writes())


@pytest.mark.parametrize("name", ["parsing_service", "docling"])
async def test_a_delivery_inside_the_stored_wait_is_a_dependency_hand_back_not_a_provider_one(
    name: str, caplog: pytest.LogCaptureFixture
) -> None:
    from app.services.messaging.provider_rate_limit import ProviderRateLimitRequeue
    from app.utils.time_conversion import get_epoch_timestamp_in_ms
    from tests.support.log_capture import logged_line

    now = get_epoch_timestamp_in_ms()
    harness = Harness(_record(indexingStatus="QUEUED", deferredUntilMs=now + 600_000))
    harness.handler.logger = logging.getLogger("dependency-outage-stored")
    payload = _payload(parseNow=False, dependencyOutageSinceMs=now - 60_000, dependencyOutageName=name)
    with caplog.at_level(logging.DEBUG, logger="dependency-outage-stored"), pytest.raises(DependencyUnavailableRequeue) as raised:
        await harness.run(payload)
    assert not isinstance(raised.value, ProviderRateLimitRequeue)
    line = logged_line(caplog.records, logging.INFO, "index.dependency_unavailable")
    assert line.__dict__["dependency"] == name and line.__dict__["cause_type"] == "StoredWait"
    assert not [r for r in caplog.records if "provider" in r.getMessage().lower()]
    # the same wait with no outage in the message is still a provider's
    harness = Harness(_record(indexingStatus="QUEUED", deferredUntilMs=now + 600_000))
    with pytest.raises(ProviderRateLimitRequeue):
        await harness.run(_payload(parseNow=False))


async def test_docling_not_serving_waits_under_the_same_bound() -> None:
    from app.services.docling.client import DoclingNotServing

    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = DoclingNotServing("Docling is not serving")
    with pytest.raises(DependencyUnavailableRequeue) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=True))
    assert raised.value.counts_toward_backstop is False


async def test_a_model_provider_refusal_keeps_its_own_arm() -> None:
    from app.services.llm_gateway.gateway import ProviderUnavailableError
    from app.services.messaging.provider_rate_limit import ProviderRateLimitRequeue

    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = ProviderUnavailableError("circuit open", provider="p", retry_after=30.0, sent=False)
    with pytest.raises(ProviderRateLimitRequeue):
        await harness.run(_payload(parseNow=False, is_final_failure=True))


@pytest.mark.parametrize("bad", ["stale", float("inf"), float("nan"), "future", -5, True, "abc"])
async def test_a_start_that_cannot_be_believed_is_ignored_and_the_clock_starts_now(
    bad: object, caplog: pytest.LogCaptureFixture
) -> None:
    """A stale copy (an older release re-published it), a future time or junk must not fail the record at its first blip, nor crash."""
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    now = get_epoch_timestamp_in_ms()
    value = now - 7 * 3_600_000 if bad == "stale" else now + 3_600_000 if bad == "future" else bad
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.handler.logger = logging.getLogger("dependency-outage-start")
    harness.fail_with = _breaker_open()
    with caplog.at_level(logging.DEBUG, logger="dependency-outage-start"), pytest.raises(DependencyUnavailableRequeue) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=False, dependencyOutageSinceMs=value))
    assert abs(raised.value.requeue_payload["dependencyOutageSinceMs"] - now) < 5_000
    assert any(r.getMessage() == "index.dependency_outage_start_ignored" for r in caplog.records)


async def test_an_infinite_start_inside_a_stored_wait_does_not_crash_the_hand_back() -> None:
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    now = get_epoch_timestamp_in_ms()
    harness = Harness(_record(indexingStatus="QUEUED", deferredUntilMs=now + 600_000))
    from app.services.messaging.provider_rate_limit import ProviderRateLimitRequeue

    with pytest.raises(ProviderRateLimitRequeue):  # the start is not believed: it is not an outage's wait
        await harness.run(_payload(parseNow=False, dependencyOutageSinceMs=float("inf")))


@pytest.mark.parametrize("final", [False, True])
async def test_a_cancel_inside_the_outage_bookkeeping_is_a_cancellation_not_a_verdict(final: bool) -> None:
    """The record's cleanup must see a cancelled delivery (left for redelivery), never a failure it writes FAILED for."""
    import asyncio

    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.graph.update_node.side_effect = asyncio.CancelledError()
    harness.fail_with = _breaker_open()
    with pytest.raises(asyncio.CancelledError):
        await harness.run(_payload(parseNow=False, is_final_failure=final))
    assert all(write.get("indexingStatus") != "FAILED" for write in harness.writes())
