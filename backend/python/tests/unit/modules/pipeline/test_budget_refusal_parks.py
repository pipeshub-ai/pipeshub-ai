"""A model gateway refusing for budget parks the stage job (a wait, never a failure), whichever call it refused.

The incident: classify jobs dead-lettered on a 402 ``budget_exceeded``, from the vector-store write (an embedding call)
and from the stage's own model call alike. Both now wait for the budget: backed off, no attempt spent, counted as paused,
logged once, and ended by the pause wall with a reason that names the budget.
"""

from __future__ import annotations

import logging

import httpx
import openai
import pytest
from google.genai import errors as genai_errors

from app.config.constants.arangodb import ProgressStatus
from app.exceptions.indexing_exceptions import VectorStoreError
from app.modules.pipeline.models import StageOutcome, StageResult
from app.modules.pipeline.stages.classify import ClassifyStage as RealClassifyStage
from app.modules.pipeline.worker import StageFailed, StagePaused
from app.modules.transformers.document_extraction import _call_failed
from app.services.extraction.client import ExtractionBudgetRefusedError
from app.services.messaging.error_classifier import is_budget_refusal
from tests.support import stage_worker_harness as hs

BODY = {"type": "budget_exceeded", "message": "model_config * on gemini budget exceeded: 100.0048 >= 100.0000 dollars"}


def _store_failure() -> VectorStoreError:
    response = httpx.Response(402, json=BODY, request=httpx.Request("POST", "http://gateway/v1/embeddings"))
    refusal = openai.APIStatusError(f"Error code: 402 - {BODY}", response=response, body=BODY)
    outer = VectorStoreError("Failed to store documents in vector store", details={"error": str(refusal)})
    outer.__cause__ = refusal
    return outer


async def test_the_real_classify_stage_parks_when_its_own_model_call_is_refused_for_budget() -> None:
    refusal = genai_errors.ClientError(402, BODY, None)
    wrapped = _call_failed("Document classification", refusal)
    wrapped.__cause__ = refusal

    class IO:
        async def current_record_ids(self, job: object) -> list[str]:
            return list(job.record_ids)  # type: ignore[attr-defined]

        async def load_blocks(self, job: object) -> object:
            return object()

        async def departments(self, org: str) -> list[str]:
            return []

        async def classify(self, *args: object) -> object:
            raise wrapped

    result = await RealClassifyStage.run(object.__new__(RealClassifyStage), hs.make_job(), IO())  # type: ignore[arg-type]
    assert result.outcome is StageOutcome.PAUSED
    assert result.waited_for == "model budget" and result.sent is False
    assert "model budget" in (result.reason or "")


async def test_the_extraction_services_budget_answer_parks_the_job_too() -> None:
    from app.modules.pipeline.stages.classify import ClassifyStage

    class IO:
        async def current_record_ids(self, job: object) -> list[str]:
            return list(job.record_ids)  # type: ignore[attr-defined]

        async def load_blocks(self, job: object) -> object:
            return object()

        async def departments(self, org: str) -> list[str]:
            return []

        async def classify(self, *args: object) -> object:
            raise ExtractionBudgetRefusedError(message="Document classification call failed: the budget is spent")

    result = await ClassifyStage.run(object.__new__(ClassifyStage), hs.make_job(), IO())  # type: ignore[arg-type]
    assert result.outcome is StageOutcome.PAUSED


async def test_a_refused_store_write_parks_without_an_error_count_or_a_warning_per_return(fleet, caplog) -> None:
    h, job = hs.BudgetHarness(fleet), hs.make_job()
    h.seed(job)
    h.stage.result = _store_failure()
    caplog.set_level(logging.DEBUG)
    for _ in range(12):
        with pytest.raises(StagePaused) as parked:
            await h.deliver(job)
        assert parked.value.counts_toward_backstop is False
        assert parked.value.delay_s > 0
    counters = h.handler.outcomes("classify")
    assert counters["paused"] == 12 and counters["error"] == 0
    assert h.state(job).status is ProgressStatus.PAUSED
    state = await h.pause_state(job)
    assert state is None or (state.sends, state.charged) == (0, 0)
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING and "budget" in r.getMessage().lower()]
    assert len(warnings) <= 1  # the first park says it; the returns repeat nothing

    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    await h.deliver(job)
    assert h.state(job).status is ProgressStatus.COMPLETED


async def test_the_wait_ends_at_the_pause_wall_and_says_it_was_the_model_budget(fleet) -> None:
    h, job = hs.BudgetHarness(fleet), hs.make_job()
    h.seed(job)
    h.stage.result = _store_failure()
    with pytest.raises(StagePaused):
        await h.deliver(job)
    reason = None
    for _ in range(60):
        h.clock.advance(3_600_000)
        try:
            await h.deliver(job)
        except StagePaused:
            continue
        except StageFailed as failed:
            reason = str(failed)
            break
    assert reason is not None, "a job refused for budget waited for ever"
    assert "model budget" in reason and "unavailable" not in reason
    assert h.state(job).status is ProgressStatus.FAILED


async def test_an_error_that_only_quotes_a_budget_body_is_not_parked(fleet) -> None:
    quoting = ValueError("could not parse row {'type': 'budget_exceeded', 'message': 'from the CSV'}")
    assert not is_budget_refusal(quoting)
    h, job = hs.BudgetHarness(fleet), hs.make_job()
    h.seed(job)
    h.stage.result = quoting
    with pytest.raises(ValueError):
        await h.deliver(job)
    assert h.handler.outcomes("classify")["error"] == 1


async def test_a_failure_reason_built_from_an_earlier_refusal_is_not_a_refusal() -> None:
    failed = StageFailed("Last status: ClientError: 402 None. " + str(BODY), record_id="r")
    assert not is_budget_refusal(failed)


async def test_nothing_caps_on_the_stage_attempt_so_a_30_hour_outage_still_ends_with_the_job_completing() -> None:
    """``state.attempt`` counts runs of the stage (it is the claim's compare-and-set token and indexes a backoff that tops out
    at five minutes); no cap reads it. A park adds one like any pause, and a job parked for 30 hours (no pause budget, so no
    wall) completes when the budget returns, with the attempt count equal to its runs."""
    h, job = hs.WorkerHarness(), hs.make_job()
    h.seed(job)
    h.stage.result = _store_failure()
    delays = []
    parks = 0
    while sum(delays) < 30 * 3600:
        with pytest.raises(StagePaused) as parked:
            await h.deliver(job)
        delays.append(parked.value.delay_s)
        parks += 1
    assert max(delays) <= 300.0 + 1.0 and parks >= 360  # backoff is bounded, so a day is hundreds of returns, not an explosion
    assert h.state(job).attempt == parks and h.state(job).status is ProgressStatus.PAUSED
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    await h.deliver(job)
    assert h.state(job).status is ProgressStatus.COMPLETED and h.state(job).attempt == parks + 1
    counters = h.handler.outcomes("classify")
    assert counters["paused"] == parks and counters["error"] == 0 and counters["failed"] == 0


async def test_with_the_pause_budget_an_outage_inside_the_wall_completes_too(fleet) -> None:
    h, job = hs.BudgetHarness(fleet), hs.make_job()
    h.seed(job)
    h.stage.result = _store_failure()
    parks = 150  # at the five-minute backoff about twelve hours: inside the 24 h wall
    for _ in range(parks):
        with pytest.raises(StagePaused):
            await h.deliver(job)
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    await h.deliver(job)
    assert h.state(job).status is ProgressStatus.COMPLETED and h.state(job).attempt == parks + 1


async def test_a_budget_park_waits_per_message_and_never_stops_the_consumer_claiming(fleet) -> None:
    """The gateway may scope a budget by org or group: one refused job says nothing of the rest."""
    for harness in (hs.WorkerHarness(), hs.BudgetHarness(fleet)):
        job = hs.make_job()
        harness.seed(job)
        harness.stage.result = _store_failure()
        with pytest.raises(StagePaused) as parked:
            await harness.deliver(job)
        assert parked.value.pauses_consumer is False and parked.value.counts_toward_backstop is False


async def test_a_bug_raised_while_handling_a_refusal_is_not_parked_as_a_spent_budget() -> None:
    from google.genai import errors as genai_errors

    try:
        try:
            raise genai_errors.ClientError(402, BODY, None)
        except Exception:
            {}["missing"]  # a bug in the handler: the refusal is only its __context__
    except KeyError as bug:
        h, job = hs.WorkerHarness(), hs.make_job()
        h.seed(job)
        h.stage.result = bug
        with pytest.raises(KeyError):
            await h.deliver(job)
        assert h.handler.outcomes("classify")["error"] == 1
