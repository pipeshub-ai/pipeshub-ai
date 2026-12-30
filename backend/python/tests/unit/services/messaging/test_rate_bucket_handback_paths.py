"""A record whose embedding could not get an admission from the shared bucket is handed back through the existing paths.

Nothing new is stored on the record: an admission wait that ran out is a provider rate limit (``EmbeddingRateLimited``), and a
bucket that stayed unreachable is a provider refusal before any send (``RateBucketUnavailable``).
"""

from __future__ import annotations

import pytest

from app.exceptions.indexing_exceptions import VectorStoreError
from app.services.llm_gateway.embedding_gateway import EmbeddingRateLimited
from app.services.llm_gateway.rate_bucket import RateBucketUnavailable
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.provider_rate_limit import ProviderRefusalRequeue
from tests.support.record_event_harness import Harness
from tests.support.record_event_harness import make_payload as _payload
from tests.support.record_event_harness import make_record as _record


def _wrapped(cause: Exception) -> VectorStoreError:
    """How a failed batch reaches the record: as the store's error, with the limiter's error as its cause."""
    error = VectorStoreError("Failed to store batch 0")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize("final", [False, True])
async def test_an_unreachable_bucket_hands_the_record_back_and_never_fails_it(final: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation: ``provider_refusal_wait`` no longer follows ``__cause__`` (or ignores ``sent=False``): the record is failed or retried
    as an ordinary failure and this test fails."""
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = _wrapped(RateBucketUnavailable())
    with pytest.raises(RequeueWithoutAttempt) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=final))
    assert raised.value.delay_s >= 30.0
    writes = harness.writes()
    assert all(w.get("indexingStatus") != "FAILED" for w in writes)
    # The wait is bounded by the stored start time, set once.
    assert sum("rateLimitedSinceMs" in w for w in writes) >= 1


async def test_an_unreachable_bucket_with_the_deferral_fields_off_waits_on_the_delivery_backstop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation: the flag-off branch of the hand-back (``ProviderRefusalRequeue``) removed, so the record takes the deferral path."""
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "false")
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = _wrapped(RateBucketUnavailable())
    with pytest.raises(ProviderRefusalRequeue) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=True))
    assert raised.value.counts_toward_backstop is True and 30.0 <= raised.value.delay_s <= 60.0
    assert all(w.get("indexingStatus") != "FAILED" for w in harness.writes())


@pytest.mark.parametrize("final", [False, True])
async def test_an_admission_wait_that_ran_out_is_a_rate_limit_hand_back_for_its_wait(final: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation: ``EmbeddingRateLimited`` no longer carries ``rate_limited = True``: the record fails on its last attempt."""
    monkeypatch.setenv("RECORD_DEFERRAL_FIELDS_WRITE", "true")
    harness = Harness(_record(indexingStatus="QUEUED"))
    harness.fail_with = _wrapped(EmbeddingRateLimited("embedding admission wait exceeded", retry_after=60.0))
    with pytest.raises(RequeueWithoutAttempt) as raised:
        await harness.run(_payload(parseNow=False, is_final_failure=final))
    assert 30.0 <= raised.value.delay_s <= 400.0
    assert all(w.get("indexingStatus") != "FAILED" for w in harness.writes())
