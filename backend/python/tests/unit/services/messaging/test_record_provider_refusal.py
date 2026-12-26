"""A model provider that refuses a call before any request left pauses the record; it never fails it.

A circuit that opened during a provider outage refused every call at once. Each refusal was an ordinary failure of the
record: three of them in a few minutes dead-lettered it FAILED, though nothing was ever sent for it (tens of thousands of
records in one outage). The refusal now hands the record back for the provider's cooldown without counting an attempt.
A failure after a request went out stays an ordinary counted one: the document may have caused it.
"""

from __future__ import annotations

import pytest

from app.exceptions.indexing_exceptions import (
    ProviderRateLimitedTooLongError,
    VectorStoreError,
)
from app.services.llm_gateway.gateway import ProviderUnavailableError
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.provider_rate_limit import ProviderRateLimitRequeue
from tests.support.record_event_harness import Harness
from tests.support.record_event_harness import make_payload as _payload
from tests.support.record_event_harness import make_record as _record


def _refusal(retry_after: float | None = 30.0) -> ProviderUnavailableError:
    return ProviderUnavailableError("circuit open", provider="p", retry_after=retry_after, sent=False)


@pytest.mark.parametrize("final", [False, True])
async def test_a_refusal_hands_the_record_back_even_on_its_last_attempt(final: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = _refusal()
    with pytest.raises(ProviderRateLimitRequeue) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=final))
    assert isinstance(raised.value, RequeueWithoutAttempt) and raised.value.delay_s >= 30.0
    assert all(write.get("indexingStatus") != "FAILED" for write in harness.writes())


@pytest.mark.parametrize("final", [False, True])
async def test_the_wrapped_refusal_of_a_store_write_is_found(final: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")
    harness = Harness(_record(indexingStatus="QUEUED"))
    try:
        raise _refusal()
    except ProviderUnavailableError as refusal:
        wrapped = VectorStoreError("Failed to store batch 0")
        wrapped.__cause__ = refusal
    harness.fail_with = wrapped
    with pytest.raises(RequeueWithoutAttempt):
        await harness.run(_payload(parseNow=False, is_final_failure=final))
    assert all(write.get("indexingStatus") != "FAILED" for write in harness.writes())


async def test_without_the_deferral_fields_it_waits_on_the_delivery_backstop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fields are off in the release that adds them: no stored time can bound the wait, so the backstop does."""
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "false")
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = _refusal(retry_after=None)
    from app.services.messaging.provider_rate_limit import (
        ProviderRefusalRequeue,  # imported here: absent before this change
    )

    with pytest.raises(ProviderRefusalRequeue) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=True))
    assert raised.value.counts_toward_backstop is True and raised.value.delay_s >= 30.0
    assert "provider stayed unavailable" in raised.value.give_up_label
    assert all(write.get("indexingStatus") != "FAILED" for write in harness.writes())


async def test_a_failure_after_a_request_went_out_is_still_an_ordinary_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = ProviderUnavailableError("503 from the provider", provider="p", retry_after=30.0, sent=True)
    with pytest.raises(Exception) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=False))
    assert not isinstance(raised.value, RequeueWithoutAttempt)


async def test_a_record_that_has_waited_past_the_limit_is_failed_with_a_reason_that_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")
    harness = Harness(_record(indexingStatus="QUEUED", rateLimitedSinceMs=1_000))
    harness.fail_with = _refusal()
    with pytest.raises(ProviderRateLimitedTooLongError) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=False))
    assert "not available" in str(raised.value) and "Reindex" in str(raised.value)


async def test_the_default_configuration_bounds_the_wait_by_wall_time_not_by_the_backstop(monkeypatch: pytest.MonkeyPatch) -> None:
    """With nothing set, a refusal is a deferral (stored start time, 6 h bound): a 3 h outage fails no record from refusals."""
    monkeypatch.delenv("RECORD_DEFERRAL_FIELDS_WRITE", raising=False)
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = _refusal()
    with pytest.raises(ProviderRateLimitRequeue) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=True))
    assert raised.value.counts_toward_backstop is False
    assert any(w.get("rateLimitedSinceMs") for w in harness.writes())


def test_a_refusal_only_in_the_context_of_another_error_is_not_a_refusal() -> None:
    from app.exceptions.indexing_exceptions import IndexingError
    from app.modules.indexing.rate_limit_deferral import provider_refusal_wait

    try:
        try:
            raise _refusal()
        except ProviderUnavailableError:
            raise IndexingError("the document could not be parsed")  # noqa: B904
    except IndexingError as got:
        assert provider_refusal_wait(got) is None
    try:
        try:
            raise _refusal()
        except ProviderUnavailableError as refusal:
            raise IndexingError("store write failed") from refusal
    except IndexingError as got:
        assert provider_refusal_wait(got) is not None
