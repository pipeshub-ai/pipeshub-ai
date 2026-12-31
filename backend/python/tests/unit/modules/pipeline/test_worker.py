"""StageJobHandler: claim, skip when current, outcomes, abandonment (UNIT-HW-01..)."""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import ClassVar
from unittest.mock import AsyncMock

import pytest

from app import plugins
from app.config.constants.arangodb import ProgressStatus
from app.exceptions.indexing_exceptions import DocumentProcessingError, ProcessingError
from app.modules.pipeline.connector_gate import ConnectorBeingDeleted
from app.modules.pipeline.models import (
    Priority,
    StageFingerprint,
    StageJob,
    StageOutcome,
    StageResult,
)
from app.modules.pipeline.stage import StageIO
from app.modules.pipeline.worker import (
    StageFailed,
    StageHeldForDelete,
    StageJobHandler,
    StagePaused,
    StageRetry,
)
from app.services.messaging.config import IndexingEvent, StreamMessage
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.work_hold import WORK_HOLD
from app.services.model_identity.errors import (
    GatewayPolicyError,
    GatewayPolicyKind,
    record_refusal,
)
from app.utils.user_errors import ENRICHMENT_FAILED, ENRICHMENT_TOO_LARGE
from tests.support import stage_worker_harness as _harness
from tests.unit.modules.pipeline.fakes import ClassifyStage, StubIO

_BudgetHarness = _harness.BudgetHarness
_CLS = _harness.POISON_CLS
_Harness = _harness.WorkerHarness
_PK = _harness.POISON_PK
_charged_pause = _harness.charged_pause
_job = _harness.make_job


@pytest.mark.asyncio
async def test_a_completed_run_records_its_fingerprint_status_and_successors() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    assert await h.deliver(job) == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
    state = h.state(job)
    assert state.status is ProgressStatus.COMPLETED
    assert state.fingerprint == h.expected_fingerprint(job) and state.attempt == 1 and state.worker_id is None
    assert (h.headlines.writes[-1][2], h.headlines.cleared[-1]) == (ProgressStatus.COMPLETED, True)
    assert len(h.producer.jobs("pipeline.summary-embed")) == 1


@pytest.mark.asyncio
async def test_unchanged_inputs_complete_without_running() -> None:  # COST-01 at the stage level
    h, job = _Harness(), _job()
    h.seed(job, fingerprint=h.expected_fingerprint(job))
    await h.deliver(job)
    assert h.stage.runs == 0
    assert h.state(job).status is ProgressStatus.COMPLETED
    assert h.headlines.writes[-1][2] is ProgressStatus.COMPLETED


@pytest.mark.asyncio
async def test_changed_config_runs_again() -> None:
    h, job = _Harness(), _job()
    h.seed(job, ProgressStatus.COMPLETED, fingerprint=h.expected_fingerprint(job))
    h.stage.config = "model-b"
    await h.deliver(job)
    assert h.stage.runs == 1
    assert h.state(job).fingerprint == h.expected_fingerprint(job)


@pytest.mark.asyncio
async def test_force_runs_even_when_current() -> None:
    h, job = _Harness(), _job(force=True)
    h.seed(job, fingerprint=h.expected_fingerprint(job))
    await h.deliver(job)
    assert h.stage.runs == 1


@pytest.mark.parametrize("status", [ProgressStatus.FAILED, ProgressStatus.SKIPPED])
@pytest.mark.asyncio
async def test_a_leftover_delivery_of_a_settled_job_does_nothing(status: ProgressStatus) -> None:
    h, job = _Harness(), _job()
    h.seed(job, status)
    assert await h.deliver(job) == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
    assert h.stage.runs == 0 and h.state(job).status is status and h.headlines.writes == []


@pytest.mark.asyncio
async def test_a_crashed_run_is_taken_over() -> None:
    h, job = _Harness(), _job()
    h.seed(job, ProgressStatus.IN_PROGRESS, worker_id="dead", attempt=1)
    await h.deliver(job)
    assert h.state(job).status is ProgressStatus.COMPLETED and h.state(job).attempt == 2


@pytest.mark.asyncio
async def test_a_missing_state_is_recreated_from_the_job() -> None:
    h, job = _Harness(), _job()
    await h.deliver(job)
    assert h.state(job).status is ProgressStatus.COMPLETED


class _RecordsIO(StubIO):
    """An IO that knows which of the job's records are still on its revision."""

    current: ClassVar[list[str]] = []

    async def current_record_ids(self, job: StageJob) -> list[str]:
        return list(self.current)


@pytest.mark.asyncio
@pytest.mark.parametrize("current, recreated", [(["rec-1"], True), ([], False)], ids=["record live", "record deleted"])
async def test_a_missing_state_is_recreated_only_while_a_record_is_left(
    current: list[str], recreated: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, job = _Harness(), _job()
    monkeypatch.setattr(_RecordsIO, "current", current)
    h.handler._io_for = _RecordsIO  # type: ignore[assignment]

    assert await h.deliver(job) == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]

    assert (job.state_key in h.states.states) is recreated
    assert h.stage.runs == (1 if recreated else 0)
    if not recreated:
        assert h.headlines.writes == [] and h.producer.sent == []
        assert h.handler.outcomes("classify")["stale"] == 1


class _UnreadableIO(StubIO):
    async def current_record_ids(self, job: StageJob) -> list[str]:
        raise ConnectionError("graph 503")


@pytest.mark.asyncio
async def test_a_failed_record_read_retries_instead_of_dropping_the_job() -> None:
    h, job = _Harness(), _job()
    h.handler._io_for = _UnreadableIO  # type: ignore[assignment]

    with pytest.raises(ConnectionError):
        await h.deliver(job)

    assert job.state_key not in h.states.states and h.stage.runs == 0
    assert h.handler.outcomes("classify")["stale"] == 0


@pytest.mark.asyncio
async def test_a_superseded_revision_is_settled_without_status_or_successors() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = StageResult(outcome=StageOutcome.STALE)
    await h.deliver(job)
    assert h.state(job).status is ProgressStatus.SKIPPED
    assert h.state(job).reason == "superseded by a newer revision"
    assert h.headlines.writes == [] and h.producer.sent == []


@pytest.mark.asyncio
async def test_a_skipped_stage_records_its_reason_and_still_dispatches() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = StageResult(outcome=StageOutcome.SKIPPED, reason="Extraction skipped: no LLM")
    await h.deliver(job)
    assert h.state(job).status is ProgressStatus.SKIPPED
    assert h.headlines.writes[-1][2:] == (ProgressStatus.SKIPPED, "rev-a", "Extraction skipped: no LLM")
    assert len(h.producer.jobs("pipeline.summary-embed")) == 1


@pytest.mark.asyncio
async def test_retry_requeues_and_counts_an_attempt() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = StageResult(outcome=StageOutcome.RETRY, reason="LLM returned nothing")
    with pytest.raises(StageRetry):
        await h.deliver(job)
    assert h.state(job).status is ProgressStatus.QUEUED and h.state(job).reason == "LLM returned nothing"
    assert not issubclass(StageRetry, RequeueWithoutAttempt)


@pytest.mark.asyncio
async def test_paused_requeues_without_an_attempt() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = StageResult(outcome=StageOutcome.PAUSED, reason="extraction breaker open")
    with pytest.raises(StagePaused) as raised:
        await h.deliver(job)
    assert isinstance(raised.value, RequeueWithoutAttempt)
    assert h.state(job).status is ProgressStatus.PAUSED


@pytest.mark.asyncio
async def test_failed_is_terminal_and_marks_the_record() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = StageResult(outcome=StageOutcome.FAILED, reason="document rejected")
    with pytest.raises(StageFailed) as raised:
        await h.deliver(job)
    assert isinstance(raised.value, ProcessingError)
    assert h.state(job).status is ProgressStatus.FAILED
    # The record shows what the failure means for the file; the stage's own text stays in its state.
    assert h.headlines.writes[-1][2:] == (ProgressStatus.FAILED, "rev-a", ENRICHMENT_FAILED)
    assert h.state(job).reason == "document rejected"


@pytest.mark.asyncio
async def test_a_file_too_large_for_the_model_fails_with_advice_that_helps() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = StageResult(outcome=StageOutcome.FAILED, reason=ENRICHMENT_TOO_LARGE)
    with pytest.raises(StageFailed):
        await h.deliver(job)
    assert h.headlines.writes[-1][2:] == (ProgressStatus.FAILED, "rev-a", ENRICHMENT_TOO_LARGE)


@pytest.mark.asyncio
async def test_exhausted_retries_mark_the_record_without_the_internal_reason() -> None:
    raw = "Classification failed: 1 validation error for DocumentClassification Invalid JSON"
    h, job = _Harness(), _job()
    h.seed(job)
    message = StreamMessage(eventType="stageJob", payload=job.model_dump(mode="json", by_alias=True))
    await h.handler.on_message_abandoned(message, reason=raw, attempts=3)
    assert h.headlines.writes[-1][2:] == (ProgressStatus.FAILED, "rev-a", ENRICHMENT_FAILED)
    assert raw in (h.state(job).reason or "")


@pytest.mark.asyncio
async def test_a_run_past_its_budget_is_retried() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.delay = 10
    type(h.stage).budget_s = 0.05
    try:
        with pytest.raises(StageRetry, match="budget"):
            await h.deliver(job)
    finally:
        type(h.stage).budget_s = 5.0
    assert h.state(job).status is ProgressStatus.QUEUED


@pytest.mark.asyncio
async def test_an_unexpected_error_leaves_a_reason_and_propagates() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = ConnectionError("graph unavailable")
    with pytest.raises(ConnectionError):
        await h.deliver(job)
    assert h.state(job).status is ProgressStatus.QUEUED
    assert h.state(job).reason == "ConnectionError: graph unavailable"


@pytest.mark.asyncio
async def test_no_successors_when_every_record_moved_on() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.headlines.moved_on = True
    await h.deliver(job)
    assert h.state(job).status is ProgressStatus.COMPLETED
    assert h.producer.sent == []


@pytest.mark.asyncio
async def test_invalid_payloads_and_unknown_stages_are_terminal() -> None:
    h = _Harness()
    with pytest.raises(StageFailed, match="invalid stage job"):
        _ = [e async for e in h.handler(StreamMessage(eventType="stageJob", payload={"stage": "classify"}))]
    with pytest.raises(StageFailed, match="no stage named 'entities'"):
        await h.deliver(_job(stage="entities"))


@pytest.mark.asyncio
async def test_outcomes_are_counted_per_stage_for_health() -> None:
    h = _Harness()
    done, current, settled, failing = (_job(virtual_record_id=f"vr-{i}") for i in range(4))
    h.seed(done)
    h.seed(current, fingerprint=h.expected_fingerprint(current))
    h.seed(settled, ProgressStatus.SKIPPED)
    h.seed(failing)
    for job in (done, current, settled):
        await h.deliver(job)
    h.stage.result = ConnectionError("graph unavailable")
    with pytest.raises(ConnectionError):
        await h.deliver(failing)
    message = StreamMessage(eventType="stageJob", payload=failing.model_dump(mode="json", by_alias=True))
    await h.handler.on_message_abandoned(message, reason="transient error", attempts=3)

    counted = {k: v for k, v in h.handler.outcomes("classify").items() if v}
    assert counted == {"completed": 1, "unchanged": 1, "duplicate": 1, "error": 1, "abandoned": 1}
    assert h.handler.outcomes("embed") == {}


class TestAbandonment:
    @pytest.mark.asyncio
    async def test_a_dead_lettered_job_is_failed_with_its_record(self) -> None:
        h, job = _Harness(), _job()
        h.seed(job, ProgressStatus.QUEUED)
        message = StreamMessage(eventType="stageJob", payload=job.model_dump(mode="json", by_alias=True))
        await h.handler.on_message_abandoned(message, reason="transient error", attempts=3)
        assert h.state(job).status is ProgressStatus.FAILED
        assert "after 3 attempt(s)" in (h.state(job).reason or "")
        assert h.headlines.writes[-1][2] is ProgressStatus.FAILED

    @pytest.mark.asyncio
    async def test_a_settled_job_is_left_alone(self) -> None:
        h, job = _Harness(), _job()
        h.seed(job, ProgressStatus.COMPLETED)
        message = StreamMessage(eventType="stageJob", payload=job.model_dump(mode="json", by_alias=True))
        await h.handler.on_message_abandoned(message, reason="x", attempts=1)
        assert h.state(job).status is ProgressStatus.COMPLETED and h.headlines.writes == []

    @pytest.mark.asyncio
    async def test_never_raises(self) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        h.states.fail_cas = True
        message = StreamMessage(eventType="stageJob", payload=job.model_dump(mode="json", by_alias=True))
        await h.handler.on_message_abandoned(message, reason="x", attempts=1)
        await h.handler.on_message_abandoned(None, reason="x", attempts=1)
        await h.handler.on_message_abandoned(StreamMessage(eventType="stageJob", payload={}), reason="x", attempts=1)


@pytest.mark.asyncio
async def test_a_paused_job_waits_longer_each_time_and_never_less_than_asked() -> None:
    from app.services.messaging.config import compute_retry_backoff_seconds

    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = StageResult(outcome=StageOutcome.PAUSED, reason="provider down", retry_after_s=40.0)
    delays: list[float | None] = []
    for _ in range(5):
        with pytest.raises(StagePaused) as raised:
            await h.deliver(job)
        assert raised.value.delay_s == max(40.0, compute_retry_backoff_seconds(h.state(job).attempt))
        delays.append(raised.value.delay_s)
    assert delays == sorted(delays) and delays[-1] == 300.0
    # A clean run that found its dependency down: the crash-loop backstop must not count it.
    assert not StagePaused.counts_toward_backstop


@pytest.mark.asyncio
async def test_a_completed_run_keeps_its_output_with_the_state() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED, output='{"summary": "s"}')
    await h.deliver(job)
    assert h.state(job).output == '{"summary": "s"}'


@pytest.mark.asyncio
async def test_an_unchanged_job_whose_output_was_rewritten_away_restores_it_without_running() -> None:
    """A re-index of unchanged content rewrote the stored record without the classification."""
    h, job = _Harness(), _job()
    kept = '{"summary": "s"}'
    h.seed(job, fingerprint=h.expected_fingerprint(job), output=kept)
    restored: list[str] = []

    async def absent(_job: StageJob, _io: StageIO) -> bool:
        return False

    async def restore(_job: StageJob, _io: StageIO, output: str, *, still_current: Callable[[], Awaitable[bool]]) -> bool:
        restored.append(output)
        return await still_current()

    setattr(h.stage, "output_present", absent)
    setattr(h.stage, "restore_output", restore)
    await h.deliver(job)

    assert restored == [kept] and h.stage.runs == 0
    assert h.state(job).status is ProgressStatus.COMPLETED


@pytest.mark.asyncio
async def test_a_kept_output_is_not_restored_over_a_run_that_claimed_the_state_meanwhile() -> None:
    """Where the job lease does not hold (it expired, or none is configured), a forced run can
    claim the state between this delivery's read and its restore."""
    h, job = _Harness(), _job()
    h.seed(job, fingerprint=h.expected_fingerprint(job), output='{"summary": "old"}')

    async def absent(_job: StageJob, _io: StageIO) -> bool:
        return False

    async def restore(_job: StageJob, _io: StageIO, _output: str, *, still_current: Callable[[], Awaitable[bool]]) -> bool:
        assert await h.states.cas(job.state_key, expected=ProgressStatus.QUEUED, new=ProgressStatus.IN_PROGRESS)
        return await still_current()

    setattr(h.stage, "output_present", absent)
    setattr(h.stage, "restore_output", restore)
    with pytest.raises(StageRetry):
        await h.deliver(job)

    assert h.stage.runs == 0 and h.state(job).status is ProgressStatus.IN_PROGRESS
    assert not h.headlines.writes


@pytest.mark.asyncio
async def test_an_unchanged_delivery_does_not_report_a_run_claimed_meanwhile_as_complete() -> None:
    h, job = _Harness(), _job()
    h.seed(job, ProgressStatus.COMPLETED, fingerprint=h.expected_fingerprint(job))

    async def present(_job: StageJob, _io: StageIO) -> bool:
        # A forced run claims the state while this delivery checks the stored record.
        assert await h.states.cas(job.state_key, expected=ProgressStatus.COMPLETED, new=ProgressStatus.IN_PROGRESS)
        return True

    setattr(h.stage, "output_present", present)
    with pytest.raises(StageRetry):
        await h.deliver(job)

    assert not h.headlines.writes and h.producer.jobs("pipeline.summary-embed") == []


@pytest.mark.asyncio
async def test_an_unchanged_job_with_nothing_kept_runs_again() -> None:
    h, job = _Harness(), _job()
    h.seed(job, fingerprint=h.expected_fingerprint(job))

    async def absent(_job: StageJob, _io: StageIO) -> bool:
        return False

    setattr(h.stage, "output_present", absent)
    await h.deliver(job)
    assert h.stage.runs == 1


@pytest.mark.asyncio
async def test_a_final_headline_runs_the_settled_hook_and_a_failing_hook_retries() -> None:
    h, job = _Harness(), _job()
    settled: list[tuple[tuple[str, ...], ProgressStatus]] = []
    fail = [True]

    async def on_settled(j: StageJob, record_ids: object, status: ProgressStatus) -> None:
        settled.append((tuple(record_ids), status))  # type: ignore[arg-type]
        if fail[0]:
            fail[0] = False
            raise RuntimeError("copies not released")

    h.handler = StageJobHandler(
        h.registry, h.states, h.headlines, h.coordinator, StubIO,
        logger=logging.getLogger("t"), worker_id="w1", clock_ms=h.clock, on_headline_settled=on_settled,
    )
    h.seed(job)
    with pytest.raises(RuntimeError):
        await h.deliver(job)
    # The redelivery finds the run complete and settles it again, without running the stage.
    await h.deliver(job)
    assert h.stage.runs == 1
    assert settled == [(("rec-1",), ProgressStatus.COMPLETED)] * 2


@pytest.mark.asyncio
async def test_no_hook_when_no_record_is_still_on_the_revision() -> None:
    h, job = _Harness(), _job()
    settled: list[object] = []

    async def on_settled(j: StageJob, record_ids: object, status: ProgressStatus) -> None:
        settled.append(record_ids)

    h.handler = StageJobHandler(
        h.registry, h.states, h.headlines, h.coordinator, StubIO,
        logger=logging.getLogger("t"), worker_id="w1", clock_ms=h.clock, on_headline_settled=on_settled,
    )
    h.headlines.moved_on = True
    h.seed(job)
    await h.deliver(job)
    assert settled == []


async def _reclaimed_and_taken_by(h: _Harness, job: StageJob, *, other: str | None) -> None:
    """While the first run is working: the sweeper takes its worker for dead and re-queues the
    state, then (with ``other``) another worker claims it as the next attempt."""
    await asyncio.sleep(0.01)
    current = h.state(job)
    h.states.states[job.state_key] = current.model_copy(update={"status": ProgressStatus.QUEUED, "worker_id": None})
    if other is not None:
        h.states.states[job.state_key] = h.state(job).model_copy(
            update={"status": ProgressStatus.IN_PROGRESS, "attempt": current.attempt + 1, "worker_id": other}
        )


@pytest.mark.asyncio
async def test_a_run_whose_state_another_worker_claimed_settles_nothing() -> None:  # review: run ownership
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.delay = 0.05
    run = asyncio.create_task(h.deliver(job))
    await _reclaimed_and_taken_by(h, job, other="w2")
    assert await run == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
    state = h.state(job)
    assert (state.status, state.attempt, state.worker_id, state.fingerprint) == (ProgressStatus.IN_PROGRESS, 2, "w2", None)
    assert h.headlines.writes == []
    assert h.producer.sent == []
    assert h.handler.outcomes("classify")["duplicate"] == 1


@pytest.mark.asyncio
async def test_a_reclaimed_run_nobody_took_over_still_records_its_result() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.delay = 0.05
    run = asyncio.create_task(h.deliver(job))
    await _reclaimed_and_taken_by(h, job, other=None)
    await run
    assert h.state(job).status is ProgressStatus.COMPLETED
    assert [w[2] for w in h.headlines.writes] == [ProgressStatus.COMPLETED]


@pytest.mark.asyncio
async def test_a_failing_run_that_lost_its_state_does_not_retry_over_the_owner() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.delay = 0.05
    h.stage.result = StageResult(outcome=StageOutcome.RETRY, reason="model produced nothing")
    run = asyncio.create_task(h.deliver(job))
    await _reclaimed_and_taken_by(h, job, other="w2")
    await run  # no StageRetry: the job is the other worker's now
    assert (h.state(job).status, h.state(job).reason) == (ProgressStatus.IN_PROGRESS, None)


@pytest.mark.asyncio
async def test_an_unchanged_completion_loses_to_a_redrive_that_finished_meanwhile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # review: fence the unchanged path
    h, job = _Harness(), _job()
    h.seed(job, ProgressStatus.COMPLETED, fingerprint=h.expected_fingerprint(job), attempt=1)
    real = h.stage.fingerprint

    async def redrive_lands_first(j: StageJob, io: StageIO) -> StageFingerprint:
        # A forced redrive claims (attempt 2) and completes between this delivery's read and its write.
        h.states.states[job.state_key] = h.state(job).model_copy(update={"attempt": 2, "output": "newer"})
        return await real(j, io)

    monkeypatch.setattr(h.stage, "fingerprint", redrive_lands_first)
    with pytest.raises(StageRetry):
        await h.deliver(job)
    assert (h.state(job).attempt, h.state(job).output) == (2, "newer")
    assert h.headlines.writes == []
    assert h.producer.sent == []


class _DeletingIO(StubIO):
    """A stage IO whose job's connector is (or is not) being deleted."""

    deleting: ClassVar[set[str]] = set()

    async def connector_deleting(self, job: StageJob) -> bool:
        return job.connector_id in self.deleting


def _harness_with(io: type[StubIO]) -> _Harness:
    h = _Harness()
    h.handler = StageJobHandler(
        h.registry, h.states, h.headlines, h.coordinator, io,
        logger=logging.getLogger("t"), worker_id="w1", clock_ms=h.clock,
    )
    return h


@pytest.mark.asyncio
async def test_a_job_of_a_connector_being_deleted_is_held_without_a_write() -> None:
    """Its records and stage states are the delete's: a claim or headline write here makes the
    delete's batch lose a write conflict on ArangoDB. Held, not settled: the delete may be put back."""
    _DeletingIO.deleting = {"conn-1"}
    h, job = _harness_with(_DeletingIO), _job()
    h.seed(job)
    with pytest.raises(StageHeldForDelete) as held:
        await h.deliver(job)
    assert held.value.counts_toward_backstop is False and held.value.delay_s == 60.0
    assert h.stage.runs == 0
    assert h.state(job).status is ProgressStatus.QUEUED and h.state(job).attempt == 0
    assert h.headlines.writes == [] and h.producer.jobs("pipeline.summary-embed") == []


@pytest.mark.asyncio
async def test_a_job_on_hold_waits_alone_and_uncharged_then_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    hold = AsyncMock()
    hold.held.return_value = True
    monkeypatch.setitem(plugins._capabilities, WORK_HOLD, hold)
    h, job = _Harness(), _job()
    h.seed(job)
    with pytest.raises(StagePaused):  # delivered before its publisher noted the publication
        await h.deliver(job)
    h.states.states[job.state_key] = h.state(job).model_copy(update={"published_at_ms": 1})
    await h.deliver(job)  # acknowledged: the sweep publishes it again after the hold
    assert h.state(job).published_at_ms is None and h.stage.runs == 0
    reporting = job.model_copy(update={"record_events": True})  # the sweep's copy would not report, so this one waits itself
    with pytest.raises(StagePaused) as held:
        await h.deliver(reporting)
    assert (held.value.counts_toward_backstop, held.value.pauses_consumer) == (False, False)
    assert 300 <= held.value.delay_s <= 600
    assert h.stage.runs == 0 and h.state(job).status is ProgressStatus.QUEUED and h.headlines.writes == []
    hold.held.return_value = False
    await h.deliver(job)
    assert h.stage.runs == 1 and h.state(job).status is ProgressStatus.COMPLETED


@pytest.mark.asyncio
async def test_a_held_job_does_not_recreate_its_state() -> None:
    _DeletingIO.deleting = {"conn-1"}
    h, job = _harness_with(_DeletingIO), _job()
    with pytest.raises(StageHeldForDelete):
        await h.deliver(job)
    assert job.state_key not in h.states.states


@pytest.mark.asyncio
async def test_a_held_job_runs_once_the_delete_is_put_back() -> None:
    _DeletingIO.deleting = {"conn-1"}
    h, job = _harness_with(_DeletingIO), _job()
    h.seed(job)
    with pytest.raises(StageHeldForDelete):
        await h.deliver(job)
    _DeletingIO.deleting = set()
    await h.deliver(job)
    assert h.stage.runs == 1 and h.state(job).status is ProgressStatus.COMPLETED


@pytest.mark.asyncio
async def test_a_delete_that_starts_mid_run_leaves_the_claim_for_the_redelivery() -> None:
    """The IO raises under the lease; nothing is settled, so the claim stays IN_PROGRESS and a
    redelivery after a revert takes it over like a crashed run's."""
    _DeletingIO.deleting = set()
    h, job = _harness_with(_DeletingIO), _job()
    h.seed(job)
    h.stage.result = ConnectorBeingDeleted("conn-1")
    with pytest.raises(StageHeldForDelete):
        await h.deliver(job)
    claimed = h.state(job)
    assert claimed.status is ProgressStatus.IN_PROGRESS and claimed.attempt == 1
    assert h.headlines.writes == []

    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    await h.deliver(job)
    assert h.state(job).status is ProgressStatus.COMPLETED and h.state(job).attempt == 2


@pytest.mark.asyncio
async def test_a_job_of_another_connector_runs_as_before() -> None:
    _DeletingIO.deleting = {"conn-other"}
    h, job = _harness_with(_DeletingIO), _job()
    h.seed(job)
    await h.deliver(job)
    assert h.stage.runs == 1 and h.state(job).status is ProgressStatus.COMPLETED


# ---- the pause budget: a paused job is bounded -------------------------------------------------------------

from app.modules.pipeline.pause_budget import PauseLimits, PauseState, Verdict  # noqa: E402
from app.modules.pipeline.pause_judge import PauseJudge  # noqa: E402
from app.modules.pipeline.pause_store import PauseStore, PauseStoreUnavailable  # noqa: E402
from app.services.llm_gateway.fleet_breaker import FleetBreaker, FleetBreakerUnavailable  # noqa: E402
from app.services.llm_gateway.fleet_redis import FleetRedis  # noqa: E402


@pytest.mark.asyncio
async def test_a_poison_job_fails_after_three_charged_sends(fleet: FleetRedis) -> None:
    """Healthy traffic keeps the key's success rate high, so each failed send is charged to the document: at the
    3rd the job is FAILED with the reason, and its headline says so. (The main-line worker pauses for ever.)"""
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _charged_pause()
    for attempt in range(1, 3):
        with pytest.raises(StagePaused):
            await h.deliver(job)
        state = await h.pause_state(job)
        assert state is not None and (state.charged, state.sends) == (attempt, attempt)
        assert h.state(job).status is ProgressStatus.PAUSED
    with pytest.raises(StageFailed) as failed:
        await h.deliver(job)
    assert "Reindex failed" in str(failed.value) and "3 times" in str(failed.value)
    assert h.state(job).status is ProgressStatus.FAILED
    assert h.state(job).reason is not None and "Reindex failed" in h.state(job).reason
    assert h.headlines.writes[-1][2] is ProgressStatus.FAILED
    assert h.stage.runs == 3


@pytest.mark.asyncio
async def test_by_default_three_uncharged_sends_end_the_job_failed_with_a_reason(fleet: FleetRedis) -> None:
    """Strict rule: no park, no second budget. Three provider-side failed sends and the job is FAILED with its reason; an
    automatic re-dispatch sends nothing."""
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _charged_pause(chargeable=False)
    for _ in range(2):
        with pytest.raises(StagePaused):
            await h.deliver(job)
    with pytest.raises(StageFailed) as failed:
        await h.deliver(job)
    assert "3 times" in str(failed.value) and "Reindex failed" in str(failed.value)
    assert h.state(job).status is ProgressStatus.FAILED and (h.state(job).reason or "").strip()
    assert h.stage.runs == 3
    h.states.states[job.state_key] = h.state(job).model_copy(update={"status": ProgressStatus.QUEUED})
    with pytest.raises(StageFailed):
        await h.deliver(job)
    assert h.stage.runs == 3, "an automatic re-dispatch makes no send"


@pytest.mark.asyncio
async def test_a_429_absorbed_before_the_wire_is_not_a_send(fleet: FleetRedis) -> None:
    """A refusal that put no request on the wire (a 429 absorbed before it reached the model) leaves the job's sends alone,
    however often it comes back."""
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _charged_pause(sent=False, chargeable=False, requests=0, reason="rate limited (429), nothing sent")
    for _ in range(10):
        with pytest.raises(StagePaused):
            await h.deliver(job)
    state = await h.pause_state(job)
    assert state is not None and (state.sends, state.charged) == (0, 0) and h.stage.runs == 10


@pytest.mark.asyncio
async def test_with_the_opt_in_epoch_a_job_whose_sends_were_not_charged_is_parked_then_failed(
    fleet: FleetRedis,
) -> None:
    h, job = _BudgetHarness(fleet, recovery_epochs=1), _job()
    h.seed(job)
    h.stage.result = _charged_pause(chargeable=False)
    for _ in range(2):
        with pytest.raises(StagePaused):
            await h.deliver(job)
    with pytest.raises(StagePaused) as third:
        await h.deliver(job)
    assert 300.0 <= third.value.delay_s <= 450.0, "a parked job looks at its key again in about 5 minutes"
    parked = h.state(job)
    assert parked.status is ProgressStatus.PAUSED and (parked.reason or "").startswith("Parked:")
    for _ in range(2):
        with pytest.raises(StagePaused):
            await h.deliver(job)
    with pytest.raises(StageFailed) as failed:
        await h.deliver(job)
    assert "3 times" in str(failed.value) and "Reindex failed" in str(failed.value)
    assert h.stage.runs == 6, "the epoch's 3 and no more"


@pytest.mark.asyncio
async def test_a_refusal_by_an_open_breaker_is_not_a_send(fleet: FleetRedis) -> None:
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _charged_pause(sent=False, chargeable=False)
    for _ in range(30):
        with pytest.raises(StagePaused):
            await h.deliver(job)
    state = await h.pause_state(job)
    assert state is not None and (state.sends, state.charged) == (0, 0)


@pytest.mark.asyncio
async def test_a_day_long_quota_outage_ends_failed_at_the_wall(fleet: FleetRedis) -> None:
    """A persistent 429 for 25 h (every send is uncharged and the counts barely move): FAILED at 24 h with the
    provider's reason."""
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    # the breaker is open: refusals, no sends
    h.stage.result = _charged_pause(sent=False, chargeable=False, reason="Model provider unavailable: ChatX:m@host is failing")
    elapsed_h = 0
    with pytest.raises(StagePaused):
        await h.deliver(job)
    while True:
        h.clock.advance(3_600_000)
        elapsed_h += 1
        try:
            await h.deliver(job)
        except StagePaused:
            assert elapsed_h < 24
            continue
        except StageFailed as failed:
            assert "24 h" in str(failed) and "ChatX:m@host" in str(failed)
            break
    assert elapsed_h == 24
    state = await h.pause_state(job)
    assert state is not None and state.sends == 0 and state.charged == 0


@pytest.mark.asyncio
async def test_an_automatic_redispatch_does_not_reset_the_pause_budget(fleet: FleetRedis) -> None:
    """A FAILED-by-budget revision gets an automatic non-forced re-dispatch: the worker FAILs it before it runs, so
    nothing is sent. A forced redrive starts a fresh budget and runs."""
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _charged_pause()
    for _ in range(2):
        with pytest.raises(StagePaused):
            await h.deliver(job)
    with pytest.raises(StageFailed):
        await h.deliver(job)
    assert h.stage.runs == 3

    # the sweeper or a connector re-sync dispatches it again: claimed QUEUED, not forced
    h.states.states[job.state_key] = h.state(job).model_copy(update={"status": ProgressStatus.QUEUED})
    with pytest.raises(StageFailed) as failed:
        await h.deliver(job)
    assert h.stage.runs == 3, "the stage must not run again: an automatic re-dispatch makes 0 sends"
    assert "Reindex failed" in str(failed.value)

    # a user's forced redrive: its claim deletes the budget, and the stage runs
    forced = _job(force=True)
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    view = job.view
    assert await h.coordinator.redrive(view, "classify", priority=Priority.BULK, force=True) is not None
    assert await h.pause_state(job) is None
    await h.deliver(forced)
    assert h.stage.runs == 4 and h.state(job).status is ProgressStatus.COMPLETED


@pytest.mark.asyncio
async def test_redis_down_defers_paused_jobs(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pause KV raises: StagePaused before ``stage.run``, 0 model calls, nothing written, whatever the job's status.
    An automatic redrive leaves a budget-failed job QUEUED with its spent budget, so an unreadable budget is never read
    as an absent one; the job runs once Redis answers."""
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _charged_pause(chargeable=False)
    with pytest.raises(StagePaused):
        await h.deliver(job)
    assert h.stage.runs == 1 and h.state(job).status is ProgressStatus.PAUSED
    before = h.state(job)

    async def broken(self, key):  # noqa: ANN202
        raise PauseStoreUnavailable("redis is down")

    monkeypatch.setattr(PauseStore, "get", broken)
    for _ in range(3):
        with pytest.raises(StagePaused) as deferred:
            await h.deliver(job)
        assert deferred.value.delay_s > 0
    assert h.stage.runs == 1, "a paused job must not run while its budget cannot be read"
    assert h.state(job) == before, "a deferral writes nothing"

    other = _job(virtual_record_id="vr-2")
    h.seed(other)
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    with pytest.raises(StagePaused):
        await h.deliver(other)
    assert h.stage.runs == 1 and h.state(other).status is ProgressStatus.QUEUED

    monkeypatch.undo()
    await h.deliver(other)
    assert h.stage.runs == 2 and h.state(other).status is ProgressStatus.COMPLETED


@pytest.mark.asyncio
async def test_completion_and_skip_keep_the_contents_budget(fleet: FleetRedis) -> None:
    """A completion, a skip and a failure all leave the content's budget (and its sends) in place."""
    for result in (
        StageResult(outcome=StageOutcome.COMPLETED),
        StageResult(outcome=StageOutcome.SKIPPED, reason="nothing"),
        StageResult(outcome=StageOutcome.FAILED, reason="bad"),
    ):
        h, job = _BudgetHarness(fleet), _job(virtual_record_id=f"vr-{result.outcome.value}")
        h.seed(job)
        await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=1, sends=2))
        h.stage.result = result
        with contextlib.suppress(StageFailed):
            await h.deliver(job)
        kept = await h.pause_state(job)
        assert kept is not None and kept.sends >= 2, result.outcome


@pytest.mark.asyncio
async def test_an_unchanged_completion_leaves_the_budget(fleet: FleetRedis) -> None:
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job, ProgressStatus.COMPLETED, fingerprint=h.expected_fingerprint(job))
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=2, sends=3))
    await h.deliver(job)
    kept = await h.pause_state(job)
    assert h.stage.runs == 0 and kept is not None and kept.sends == 3, "the content's budget is not this copy's to delete"


@pytest.mark.asyncio
async def test_a_job_that_waited_through_a_long_key_hold_is_not_failed_on_wake(fleet: FleetRedis) -> None:
    """A long key hold, through the worker's pre-run check: the job pauses once, the key is held for 30 h while the job wakes
    hourly (refused, nothing sent), then it runs. The wall excludes the key's hold ledger on every path."""
    from app.services.llm_gateway.fleet_hold import HoldEntry, HoldKeeper

    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _charged_pause(sent=False, chargeable=False)
    with pytest.raises(StagePaused):
        await h.deliver(job)
    breaker = FleetBreaker(fleet)
    keeper = HoldKeeper(fleet, breaker, clock_ms=h.clock)
    for i in range(3):
        capped = await breaker.register_capped(_PK, _CLS, f"o-{i}", label="ChatX:m@host", reason="charged_cap")
    await keeper.note_hold(HoldEntry(_PK, _CLS, capped.episode, "ChatX:m@host", h.clock(), "org-1", 3))
    for _ in range(30):
        h.clock.advance(3_600_000)
        assert await keeper.tick() == 1
        with pytest.raises(StagePaused):
            await h.deliver(job)  # the pre-run check passes (the hold is excluded) and the stage refuses again
    assert h.stage.runs == 31, "the job ran (and paused) on every wake: it was never failed before it ran"
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    await fleet.client().delete(breaker.hold_key(_PK, _CLS))
    h.clock.advance(1000)
    await keeper.tick()
    await h.deliver(job)
    assert h.state(job).status is ProgressStatus.COMPLETED


@pytest.mark.asyncio
async def test_the_budget_clock_is_redis_time(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replicas with different host clocks must agree on a job's wall: the judge reads Redis TIME, not the host clock.
    The Redis server here runs an hour ahead of this host, so a judge that read the host clock would be an hour off."""
    import time

    judge = PauseJudge(PauseStore(), limits=PauseLimits())  # no injected clock
    fleet.clock_ms = None  # the real Redis TIME
    client = fleet.client()
    real_time = client.time

    async def an_hour_ahead() -> tuple[int, int]:
        seconds, micros = await real_time()
        return int(seconds) + 3600, int(micros)

    monkeypatch.setattr(client, "time", an_hour_ahead)
    assert fleet.client().time is an_hour_ahead, "the fleet must hand out the client the skew was applied to"
    job = _job()
    decision = await judge.judge(job, _charged_pause(sent=False, chargeable=False))
    assert decision is not None
    server_ms = await FleetBreaker(fleet).now_ms()
    host_ms = int(time.time() * 1000)
    assert server_ms - host_ms > 3_500_000
    assert abs(decision.decision.state.since_ms - server_ms) < 5000


@pytest.mark.asyncio
async def test_a_paused_job_warns_once_per_episode_not_on_every_wake() -> None:
    """The first pause of an episode is a WARNING; a wake that pauses again is routine. After the job completes, the
    next pause starts a new episode and warns again."""
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = StageResult(outcome=StageOutcome.PAUSED, reason="Model provider unavailable: down")
    levels = []
    for _ in range(3):
        with pytest.raises(StagePaused) as paused:
            await h.deliver(job)
        levels.append(paused.value.log_level)
    assert levels == [logging.WARNING, logging.DEBUG, logging.DEBUG]
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    await h.deliver(job.model_copy(update={"force": True}))
    h.stage.result = StageResult(outcome=StageOutcome.PAUSED, reason="Model provider unavailable: down")
    with pytest.raises(StagePaused) as paused:
        await h.deliver(job.model_copy(update={"force": True}))
    assert paused.value.log_level == logging.WARNING


@pytest.mark.asyncio
async def test_a_job_with_a_tier_and_priority_a_newer_release_added_still_runs() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    payload = {**job.model_dump(mode="json", by_alias=True), "tier": "nano", "priority": "urgent"}

    events = [event.event async for event in h.handler(StreamMessage(eventType="stageJob", payload=payload))]

    assert events == [IndexingEvent.PARSING_COMPLETE, IndexingEvent.INDEXING_COMPLETE]
    assert h.stage.runs == 1
    assert h.state(job).status is ProgressStatus.COMPLETED


# ---- the budget is updated atomically, fenced by attempt, and a hold's redrives are kept until done -----------------


@pytest.mark.asyncio
async def test_concurrent_pauses_of_one_job_lose_no_send(fleet: FleetRedis) -> None:
    """Two deliveries of one job judge their pauses at the same time: every send is counted (each is added in Redis, not
    read, changed and written back)."""
    h, job = _BudgetHarness(fleet), _job()
    judge = PauseJudge(h.store, clock_ms=h.clock, limits=PauseLimits(sends=1000))
    pause = _charged_pause(chargeable=False, requests=1)
    await asyncio.gather(*(judge.judge(job, pause, attempt=i) for i in range(1, 41)))
    state = await h.pause_state(job)
    assert state is not None and state.sends == 40


@pytest.mark.asyncio
async def test_a_finished_run_gives_up_only_its_own_reservation(fleet: FleetRedis) -> None:
    """The budget is the content's, shared by every copy: a run that completes (any attempt number, as copies' attempts are not
    comparable) releases its own reservation and leaves the sends other copies made. Before, the completion of one copy deleted
    the budget the others had spent."""
    h, job = _BudgetHarness(fleet), _job()
    other = _job(virtual_record_id="vr-copy", text_digest=job.text_digest, blocks_digest=job.blocks_digest)
    assert other.budget_key == job.budget_key
    await h.judge.judge(job, _charged_pause(chargeable=False, requests=3), attempt=2)
    assert await h.judge.reserve(other, attempt=2, stale_ms=60_000) == 0, "the copy's run holds a reservation"
    await h.judge.release(other, attempt=2)  # the copy completes at the same attempt number
    kept = await h.pause_state(job)
    assert kept is not None and kept.sends == 3, "the sends of the other copy are still counted"


@pytest.mark.asyncio
async def test_a_known_cap_holds_when_the_hold_ledger_cannot_be_read(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """3 sends (and no epoch left) are known from the budget; the ledger (needed only for the wall) is down. The job is failed, not run."""
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job, ProgressStatus.PAUSED)
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), sends=3, epochs=1, scope=f"{_PK}:{_CLS}"))

    async def down(self, *scopes):  # noqa: ANN202
        raise FleetBreakerUnavailable("ledger down")

    monkeypatch.setattr(FleetBreaker, "ledger", down)
    with pytest.raises(StageFailed):
        await h.deliver(job)
    assert h.stage.runs == 0 and h.state(job).status is ProgressStatus.FAILED


@pytest.mark.asyncio
async def test_a_hold_redrive_is_owed_until_the_job_settles_and_its_reset_succeeds(
    fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hold names a capped job that is still running: it is owed, not dropped. Once it has settled FAILED, the
    leader's pass redrives it, but only after its charge count was reset; a reset that fails leaves it owed."""
    h, job = _BudgetHarness(fleet, recovery_epochs=1), _job()
    scope = f"{_PK}:{_CLS}"
    h.seed(job, ProgressStatus.IN_PROGRESS)
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=3, sends=3, scope=scope))
    await h.store.add_redrives(scope, [job.state_key])

    assert await h.handler.retry_hold_redrives() == 0
    assert await h.store.pending_redrives() == {scope: [(job.state_key, "")]}, "still running: owed"

    h.states.put(h.state(job).model_copy(update={"status": ProgressStatus.FAILED}))
    real_release = PauseStore.new_epoch
    calls = {"n": 0}

    async def flaky(self, key, episode="", **kwargs):  # noqa: ANN202
        calls["n"] += 1
        if calls["n"] == 1:
            raise PauseStoreUnavailable("redis blinked")
        return await real_release(self, key, episode, **kwargs)

    monkeypatch.setattr(PauseStore, "new_epoch", flaky)
    assert await h.handler.retry_hold_redrives() == 0
    assert h.state(job).status is ProgressStatus.FAILED, "no redrive with the old charge count"
    assert await h.store.pending_redrives() == {scope: [(job.state_key, "")]}

    assert await h.handler.retry_hold_redrives() == 1
    after = await h.pause_state(job)
    assert after is not None and (after.charged, after.sends, after.epochs) == (0, 0, 1)
    assert h.state(job).status is not ProgressStatus.FAILED
    assert await h.store.pending_redrives() == {}


@pytest.mark.asyncio
async def test_a_hold_whose_own_reset_fails_owes_every_job_and_the_job_is_not_failed_on_wake(
    fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(Opt-in recovery epoch.) The third capped job opens the hold, and its own charge-count reset fails right after. Every capped job is still
    owed (the breaker's script recorded them with the hold), and the job's next wake resets it instead of failing it at
    the charged cap while the key is on hold."""
    h = _BudgetHarness(fleet, recovery_epochs=1)
    jobs = [_job(virtual_record_id=f"vr-{i}") for i in range(3)]
    h.stage.result = _charged_pause(charged=3, requests=3)
    for job in jobs[:2]:
        h.seed(job)
        with pytest.raises(StageFailed):
            await h.deliver(job)
    third = jobs[2]
    h.seed(third)
    real_release = PauseStore.new_epoch

    async def down_for_the_third(self, key, episode="", **kwargs):  # noqa: ANN202
        if key == third.budget_key:
            raise PauseStoreUnavailable("redis blinked")
        return await real_release(self, key, episode, **kwargs)

    monkeypatch.setattr(PauseStore, "new_epoch", down_for_the_third)
    with pytest.raises(StagePaused):
        await h.deliver(third)
    monkeypatch.undo()
    scope = f"{_PK}:{_CLS}"
    assert await h.store.is_owed(scope, third.state_key)
    assert all(h.state(job).status is not ProgressStatus.FAILED for job in jobs[:2]), "the hold redrove the others"

    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    await h.deliver(third)
    assert h.state(third).status is ProgressStatus.COMPLETED, "its charges were the key's: not failed on wake"
    assert not await h.store.is_owed(scope, third.state_key)


# ---- a run's spend is reserved when it starts and committed whatever its outcome --------------------------------------


class _SpendingStage(ClassifyStage):
    """A stage whose run makes ``failed`` failed sends (as its model calls would) and then returns ``result``."""

    def __init__(self, failed: int, result: StageResult) -> None:
        super().__init__()
        self.failed = failed
        self.result = result
        self.allowances: list[int | None] = []

    async def run(self, job: StageJob, io: StageIO) -> StageResult:
        from app.services.llm_gateway.gateway import current_job_trace

        trace = current_job_trace()
        assert trace is not None
        self.allowances.append(trace.meter.allowance)
        trace.meter.failed += self.failed
        self.runs += 1
        return self.result


def _with_stage(h: _BudgetHarness, stage: ClassifyStage) -> None:
    h.stage = stage
    h.registry._stages[stage.name] = stage  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_the_sends_of_a_run_that_retries_are_committed(fleet: FleetRedis) -> None:
    """A run that sent and then asked to retry (the save found the record busy) still spent them: the next run gets
    only what is left, so retries cannot take the job past the send cap."""
    h, job = _BudgetHarness(fleet), _job()
    stage = _SpendingStage(1, StageResult(outcome=StageOutcome.RETRY, reason="record busy"))
    _with_stage(h, stage)
    h.seed(job)
    with pytest.raises(StageRetry):
        await h.deliver(job)
    state = await h.pause_state(job)
    assert state is not None and state.sends == 1 and state.due_ms > h.clock(), "its next send waits the backoff too"
    with pytest.raises(StageRetry):
        await h.deliver(job)
    with pytest.raises(StageRetry):
        await h.deliver(job)
    assert stage.allowances == [1, 1, 1]
    state = await h.pause_state(job)
    assert state is not None and state.sends == 3


@pytest.mark.asyncio
async def test_twin_runs_share_one_allowance(fleet: FleetRedis) -> None:
    """While one run holds its reservation, a twin of the same job gets only what is left, and nothing once the first
    holds it all; a run that died is counted as having spent its share once its reservation goes stale."""
    h, job = _BudgetHarness(fleet), _job()
    stale_ms = 10_000
    assert await h.judge.reserve(job, attempt=1, stale_ms=stale_ms) == 1, "a run may make one failed send"
    assert await h.judge.reserve(job, attempt=2, stale_ms=stale_ms) == 1, "a twin gets one of the 2 that are left"
    assert await h.judge.reserve(job, attempt=3, stale_ms=stale_ms) == 1
    assert await h.judge.reserve(job, attempt=4, stale_ms=stale_ms) == 0, "3 runs hold all 3 sends"
    from app.services.llm_gateway.gateway import JobTrace

    trace = JobTrace()
    trace.meter.failed = 1
    await h.judge.commit(job, attempt=1, trace=trace)
    h.clock.advance(stale_ms + 1)
    assert await h.judge.reserve(job, attempt=5, stale_ms=stale_ms) == 0, "runs 2 and 3 died holding 1 each: spent"
    state = await h.pause_state(job)
    assert state is not None and state.sends == 3


@pytest.mark.asyncio
async def test_owed_redrives_are_found_from_the_owed_sets_when_the_index_lost_them(fleet: FleetRedis) -> None:
    """A hold made its capped jobs owed (in the breaker's script), but noting the scope in the index failed after: the
    leader's first pass finds the owed set by scanning and redrives the FAILED job, which would not wake by itself."""
    h, job = _BudgetHarness(fleet, recovery_epochs=1), _job()
    scope = f"{_PK}:{_CLS}"
    h.seed(job, ProgressStatus.FAILED)
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=3, sends=3, scope=scope))
    await fleet.client().hset(fleet.key(f"sg:{{p:{scope}}}:owed"), job.state_key, "ep-1")
    assert await h.store.pending_redrives() == {}, "the index does not know the scope"
    assert await h.handler.retry_hold_redrives() == 1
    assert h.state(job).status is not ProgressStatus.FAILED


@pytest.mark.asyncio
async def test_an_owed_scope_noted_again_is_not_removed_by_a_pass_that_saw_it_empty(fleet: FleetRedis) -> None:
    """A pass read the scope's set empty and is about to drop it from the index while a hold notes it again: the
    removal compares the add count it read, so the new note stays."""
    from app.modules.pipeline import pause_store as store_module

    h = _BudgetHarness(fleet)
    index = h.store._redrive_index()  # type: ignore[attr-defined]
    await h.store.note_owed_scope("pk:s")
    seen = await fleet.client().zscore(index, "pk:s")
    await h.store.note_owed_scope("pk:s")  # noted again after the pass read it
    await h.store._eval(store_module._REMOVE_IF_SCORE, [index], "pk:s", repr(float(seen)))  # type: ignore[attr-defined]
    assert await fleet.client().zscore(index, "pk:s") is not None



@pytest.mark.asyncio
async def test_a_repeated_redrive_pass_does_not_clear_the_charges_of_the_run_it_started(fleet: FleetRedis) -> None:
    """A pass reset the job's charges and redrove it, but marking it done failed. The new run charges 2 and pauses. The
    next pass finds the job still owed: the reset already happened for this hold episode, so the 2 charges stay."""
    h, job = _BudgetHarness(fleet, recovery_epochs=1), _job()
    scope = f"{_PK}:{_CLS}"
    h.seed(job, ProgressStatus.FAILED)
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=3, sends=3, scope=scope))
    await h.store.add_redrives(scope, [job.state_key], episode="ep-1")
    assert await h.store.new_epoch(job.budget_key, "ep-1", max_epochs=1)
    await h.store.apply(
        job.budget_key, attempt=5, sends=2, charged=2, trials=0, since_ms=h.clock(), ledger_at_since=0, scope=scope
    )
    h.states.put(h.state(job).model_copy(update={"status": ProgressStatus.PAUSED}))
    assert await h.handler.retry_hold_redrives() == 1, "nothing more is owed"
    state = await h.pause_state(job)
    assert state is not None and state.charged == 2, "the new run's charges are kept"


@pytest.mark.asyncio
async def test_a_pause_whose_verdict_could_not_be_written_keeps_the_run_s_share(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """At 2 sends a run makes its last failed send, and Redis fails before the verdict is written. Its reservation
    stays, so the next delivery gets no send until the store answers; it never gets back a send that was spent."""
    h, job = _BudgetHarness(fleet), _job()
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), sends=2))
    assert await h.judge.reserve(job, attempt=1, stale_ms=60_000) == 1

    async def down(self, *args, **kwargs):  # noqa: ANN202
        raise PauseStoreUnavailable("redis blinked")

    monkeypatch.setattr(PauseStore, "apply", down)
    assert await h.judge.judge(job, _charged_pause(requests=1), attempt=1) is None
    monkeypatch.undo()
    assert await h.judge.reserve(job, attempt=2, stale_ms=60_000) == 0


@pytest.mark.asyncio
async def test_a_budget_a_commit_creates_starts_at_the_keys_ledger_now(fleet: FleetRedis) -> None:
    """The key was on hold an hour before this job's first failed send: that hour is not subtracted from its wall."""
    from app.services.llm_gateway.gateway import JobTrace

    h, job = _BudgetHarness(fleet), _job()
    scope = f"{_PK}:{_CLS}"
    await fleet.client().set(fleet.key(f"sg:hold:ledger:{{{scope}}}"), 3_600_000)
    trace = JobTrace()
    trace.meter.failed = 2
    trace.note_attempt(_PK, _CLS, "P", chargeable=False, trial=False)
    await h.judge.commit(job, attempt=1, trace=trace)
    state = await h.pause_state(job)
    assert state is not None and state.ledger_at_since == 3_600_000


@pytest.mark.asyncio
async def test_a_wake_after_this_episodes_reset_judges_the_new_runs_charges(fleet: FleetRedis) -> None:
    """The job was reset and redriven for this hold episode; its new run then reached the charged cap on its own. Still
    owed (marking it done failed), its next wake fails it at that cap instead of zeroing the count again."""
    h, job = _BudgetHarness(fleet, recovery_epochs=1), _job()
    scope = f"{_PK}:{_CLS}"
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=3, sends=3, scope=scope))
    await h.store.add_redrives(scope, [job.state_key], episode="ep-1")
    await h.store.new_epoch(job.budget_key, "ep-1", max_epochs=1)
    await h.store.apply(job.budget_key, attempt=3, sends=6, charged=6, trials=0, since_ms=h.clock(), ledger_at_since=0, scope=scope)
    refusal = await h.judge.spent(job, await h.pause_state(job))
    assert refusal is not None and refusal[0] is Verdict.FAIL_CHARGED


@pytest.mark.asyncio
async def test_an_owed_redrive_whose_publish_failed_is_sent_by_the_next_pass(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The pass reset the job's charges for this episode, then the redrive's publish was refused and the job went back
    to FAILED. The job is still owed, so the next pass redrives it, although this episode's reset was already done."""
    h, job = _BudgetHarness(fleet, recovery_epochs=1), _job()
    scope = f"{_PK}:{_CLS}"
    h.seed(job, ProgressStatus.FAILED)
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=3, sends=3, scope=scope))
    await h.store.add_redrives(scope, [job.state_key], episode="ep-1")
    real_redrive = h.coordinator.redrive
    calls = {"n": 0}

    async def refused_once(*args, **kwargs):  # noqa: ANN202
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("broker refused the publish")
        return await real_redrive(*args, **kwargs)

    monkeypatch.setattr(h.coordinator, "redrive", refused_once)
    assert await h.handler.retry_hold_redrives() == 0
    assert h.state(job).status is ProgressStatus.FAILED and await h.store.is_owed(scope, job.state_key)
    assert await h.handler.retry_hold_redrives() == 1
    assert h.state(job).status is not ProgressStatus.FAILED, "redriven by the next pass"
    assert not await h.store.is_owed(scope, job.state_key)


@pytest.mark.asyncio
async def test_a_wake_that_raced_the_reset_judges_the_budget_as_stored_now(fleet: FleetRedis) -> None:
    """The wake read charged=6, then the leader reset this episode before the wake's own reset: the wake gets ALREADY
    and must judge the stored budget (0 charges), not its stale snapshot, so the job runs."""
    h, job = _BudgetHarness(fleet, recovery_epochs=1), _job()
    scope = f"{_PK}:{_CLS}"
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=3, sends=3, scope=scope))
    await h.store.add_redrives(scope, [job.state_key], episode="ep-1")
    stale = await h.pause_state(job)
    await h.store.new_epoch(job.budget_key, "ep-1", max_epochs=1)  # the leader, between the wake's read and its reset
    assert await h.judge.spent(job, stale) is None


@pytest.mark.asyncio
async def test_a_job_that_reached_the_charged_cap_without_pausing_counts_toward_the_hold(fleet: FleetRedis) -> None:
    """A run that does not pause (an SDK retry's failed request, then a clean answer or a crash) commits charged sends. When
    they reach the cap, the next delivery counts the job as capped on its key like a PAUSED outcome does: the third distinct
    job holds the key and is redriven with a fresh count, not failed."""
    h, job = _BudgetHarness(fleet, recovery_epochs=1), _job()
    scope = f"{_PK}:{_CLS}"
    breaker = FleetBreaker(fleet)
    for i in range(2):
        await breaker.register_capped(_PK, _CLS, f"o-{i}", label="ChatX:m@host", reason="charged_cap")
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=3, sends=3, scope=scope))

    assert await h.judge.spent(job, await h.pause_state(job)) is None
    state = await h.pause_state(job)
    assert state is not None and state.charged == 0 and state.sends == 0 and state.epochs == 1
    assert await breaker.hold(_PK, _CLS) is not None, "the key is held"


@pytest.mark.asyncio
async def test_a_lone_job_at_the_charged_cap_without_pausing_still_fails(fleet: FleetRedis) -> None:
    h, job = _BudgetHarness(fleet), _job()
    scope = f"{_PK}:{_CLS}"
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=3, sends=3, scope=scope))
    refusal = await h.judge.spent(job, await h.pause_state(job))
    assert refusal is not None and refusal[0] is Verdict.FAIL_CHARGED
    assert await FleetBreaker(fleet).hold(_PK, _CLS) is None


@pytest.mark.asyncio
async def test_a_failing_reconcile_scan_does_not_stop_the_owed_redrives(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scope index is a fast path. A reconcile scan that cannot run (a node down) is logged and the pass goes on with
    the index it has; the pass counter still advances, so the next tick does not retry only the scan."""
    h, job = _BudgetHarness(fleet), _job()
    scope = f"{_PK}:{_CLS}"
    h.seed(job, ProgressStatus.FAILED)
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=3, sends=3, scope=scope))
    await h.store.add_redrives(scope, [job.state_key], episode="ep-1")

    async def down(self):  # noqa: ANN202
        raise PauseStoreUnavailable("scan failed")

    monkeypatch.setattr(PauseStore, "reconcile_owed", down)
    before = h.handler._redrive_passes
    assert await h.handler.retry_hold_redrives() == 1
    assert h.handler._redrive_passes == before + 1


@pytest.mark.asyncio
async def test_the_stage_worker_pauses_not_fails_on_a_precision_flip() -> None:
    from app.exceptions.indexing_exceptions import IndexingError
    from app.modules.pipeline.worker import StageWaitsForPrecision
    from app.services.messaging.precision_flip import PrecisionFlip

    inner = RuntimeError("Failed to store batch 0")
    inner.__cause__ = PrecisionFlip("the index holds int8-w and the server now produces fp32", delay_s=60.0)
    outer = IndexingError("Failed to store documents")
    outer.__cause__ = inner
    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = outer  # raised by the stage itself, so the worker's claim and settle code runs
    with pytest.raises(StageWaitsForPrecision) as caught:
        await h.deliver(job)
    assert caught.value.delay_s == 60.0 and caught.value.pauses_consumer is False and caught.value.counts_toward_backstop is False
    # Settled as queued, not failed or paused: the redelivery claims it again and the job finishes.
    waiting = h.state(job)
    assert waiting.status is ProgressStatus.QUEUED and waiting.attempt == 1
    assert h.headlines.writes == [] and h.stage.runs == 1

    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    await h.deliver(job)
    assert h.state(job).status is ProgressStatus.COMPLETED and h.state(job).attempt == 2


@pytest.mark.asyncio
async def test_any_other_error_still_leaves_the_worker_as_it_did() -> None:
    from unittest.mock import AsyncMock

    h, job = _Harness(), _job()
    h.seed(job)
    h.handler._handle = AsyncMock(side_effect=ProcessingError("boom"))
    with pytest.raises(ProcessingError):
        await h.deliver(job)


class TestEndLine:
    """A stage delivery's one line is the consumer's index.end; the worker only notes the job on it."""

    @staticmethod
    async def _deliver_in_a_record(h: _Harness, job: StageJob, caplog) -> list[logging.LogRecord]:
        from app.utils import indexing_timing as timing

        timeline, token = timing.begin_record(None, "stageJob", "light")
        outcome = "failed"
        with caplog.at_level(logging.DEBUG):
            try:
                await h.deliver(job)
                outcome = "ok"
            except Exception as e:
                timing.note(exc=e)
            finally:
                timing.end_record(timeline, token, outcome=outcome, logger=logging.getLogger("t.consumer"))
        return [r for r in caplog.records if r.getMessage() == timing.INDEX_END]

    @pytest.mark.asyncio
    async def test_a_completed_job_is_one_line_naming_the_job(self, caplog) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        (end,) = await self._deliver_in_a_record(h, job, caplog)
        assert (end.outcome, end.stage, end.job, end.record_id) == ("success", "classify", job.job_id, "rec-1")
        assert [r for r in caplog.records if r.name == "t" and r.levelno >= logging.WARNING] == []

    @pytest.mark.asyncio
    async def test_a_failing_stage_is_one_failure_line(self, caplog) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        h.stage.result = ProcessingError("model refused")
        (end,) = await self._deliver_in_a_record(h, job, caplog)
        assert (end.outcome, end.stage, end.error_type) == ("failure", "classify", "ProcessingError")
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == ["index.end"]

    @pytest.mark.asyncio
    async def test_a_failure_whose_state_another_worker_took_leaves_one_warning(self, caplog) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        h.stage.delay = 0.05
        h.stage.result = ProcessingError("Quarterly-Secret-Plan.docx could not be classified")
        with caplog.at_level(logging.DEBUG):
            run = asyncio.create_task(h.deliver(job))
            await _reclaimed_and_taken_by(h, job, other="w2")
            await run
        (line,) = [r for r in caplog.records if r.getMessage() == "stage.run_failed"]
        assert (line.levelno, line.reason, line.error_type) == (logging.WARNING, "superseded", "ProcessingError")
        assert not hasattr(line, "error_message")


# A swallowed failure keeps its text unless the exception can quote the document (its name, its content).
_SWALLOWED = [
    (lambda: ConnectionError("graph unavailable"), True),
    (lambda: DocumentProcessingError("Failed to process document: Quarterly-Secret-Plan.docx"), False),
]


class TestStageOutcomeOnEndLine:
    """P6b-4: what the stage did, on the delivery's one index.end (docs/logging.md, "Indexing")."""

    @staticmethod
    async def _end(h: _Harness, job: StageJob, caplog, *, during=None) -> logging.LogRecord:
        from app.utils import indexing_timing as timing

        timeline, token = timing.begin_record(None, "stageJob", "light")
        outcome = "failed"
        with caplog.at_level(logging.DEBUG):
            try:
                run = asyncio.create_task(h.deliver(job))
                if during is not None:
                    await during()
                await run
                outcome = "ok"
            except Exception as e:
                timing.note(exc=e)
            finally:
                timing.end_record(timeline, token, outcome=outcome, logger=logging.getLogger("t.consumer"))
        (end,) = [r for r in caplog.records if r.getMessage() == timing.INDEX_END]
        return end

    @pytest.mark.asyncio
    async def test_unchanged_is_skipped(self, caplog) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        await h.deliver(job)  # completes and stores its fingerprint
        caplog.clear()
        end = await self._end(h, job, caplog)
        assert (end.outcome, end.reason) == ("skipped", "unchanged")
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO] == ["index.end"]

    @pytest.mark.asyncio
    async def test_an_already_settled_job_is_skipped_as_a_duplicate_with_no_info_line(self, caplog) -> None:
        h, job = _Harness(), _job()
        h.seed(job, ProgressStatus.FAILED)
        end = await self._end(h, job, caplog)
        assert (end.outcome, end.reason) == ("skipped", "duplicate")
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO] == ["index.end"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("result", "reason"), [
        (StageResult(outcome=StageOutcome.SKIPPED, reason="free text, not copied"), "not_applicable"),
        (StageResult(outcome=StageOutcome.STALE), "stale"),
    ])
    async def test_a_run_that_did_nothing_is_skipped(self, caplog, result, reason) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        h.stage.result = result
        end = await self._end(h, job, caplog)
        assert (end.outcome, end.reason, end.stage_attempt) == ("skipped", reason, 1)
        assert not hasattr(end, "stage_outcome")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("result", "outcome"), [
        (StageResult(outcome=StageOutcome.COMPLETED), "completed"),
        (StageResult(outcome=StageOutcome.RETRY, reason="model produced nothing"), "retry"),
        (StageResult(outcome=StageOutcome.PAUSED, reason="breaker open"), "paused"),
        (StageResult(outcome=StageOutcome.FAILED, reason="bad input"), "failed"),
    ])
    async def test_a_run_says_its_stage_outcome_and_attempt(self, caplog, result, outcome) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        h.stage.result = result
        end = await self._end(h, job, caplog)
        assert (end.stage_outcome, end.stage_attempt) == (outcome, 1)

    @pytest.mark.asyncio
    async def test_a_run_past_its_budget_says_so(self, caplog) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        h.stage.budget_s = 0.01
        h.stage.delay = 0.2
        end = await self._end(h, job, caplog)
        assert (end.stage_outcome, end.timeout_s) == ("retry", 0.01)

    @pytest.mark.asyncio
    async def test_a_shorter_timeout_inside_the_stage_is_not_its_budget(self, caplog) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        h.stage.result = TimeoutError()  # a dependency's own timeout, long before the stage budget
        end = await self._end(h, job, caplog)
        assert end.stage_outcome == "retry"
        assert not hasattr(end, "timeout_s")

    @pytest.mark.asyncio
    async def test_an_error_has_no_stage_outcome(self, caplog) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        h.stage.result = ProcessingError("model refused")
        end = await self._end(h, job, caplog)
        assert (end.outcome, end.error_type) == ("failure", "ProcessingError")
        assert not hasattr(end, "stage_outcome")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("result", [
        StageResult(outcome=StageOutcome.COMPLETED),
        StageResult(outcome=StageOutcome.FAILED, reason="bad input"),
        StageResult(outcome=StageOutcome.PAUSED, reason="breaker open"),
    ], ids=["completed", "failed", "paused"])
    async def test_a_run_whose_state_another_worker_took_is_superseded(self, caplog, result) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        h.stage.delay = 0.05
        h.stage.result = result
        end = await self._end(h, job, caplog, during=lambda: _reclaimed_and_taken_by(h, job, other="w2"))
        assert (end.outcome, end.reason, end.stage_attempt, end.owner_attempt) == ("skipped", "superseded", 1, 2)
        assert not hasattr(end, "stage_outcome")  # the run's result was not recorded
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []
        assert h.handler.outcomes("classify")["duplicate"] == 1  # the metric key is unchanged

    @pytest.mark.asyncio
    async def test_a_job_whose_state_a_newer_release_owns_is_skipped(self, caplog) -> None:
        from app.modules.pipeline.models import ForeignStatus

        h, job = _Harness(), _job()
        h.seed(job, ForeignStatus("ARCHIVED_BY_A_NEWER_RELEASE"))  # type: ignore[arg-type]
        end = await self._end(h, job, caplog)
        assert (end.outcome, end.reason, end.foreign_status) == ("skipped", "foreign_state", "ARCHIVED_BY_A_NEWER_RELEASE")
        assert h.stage.runs == 0
        assert self._info_and_up(caplog) == ["index.end"]

    @staticmethod
    def _info_and_up(caplog) -> list[str]:
        return [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]

    @pytest.mark.asyncio
    async def test_a_job_whose_records_are_gone_is_stale_with_no_other_info_line(self, caplog, monkeypatch) -> None:
        h, job = _Harness(), _job()
        monkeypatch.setattr(_RecordsIO, "current", [])
        h.handler._io_for = _RecordsIO  # type: ignore[assignment]
        end = await self._end(h, job, caplog)
        assert (end.outcome, end.reason) == ("skipped", "stale")
        assert self._info_and_up(caplog) == ["index.end"]

    @pytest.mark.asyncio
    async def test_a_completed_run_with_no_bound_record_left_writes_no_other_info_line(self, caplog) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        h.headlines.moved_on = True
        end = await self._end(h, job, caplog)
        assert end.stage_outcome == "completed"
        assert self._info_and_up(caplog) == ["index.end"]

    @pytest.mark.asyncio
    async def test_a_job_held_for_a_connector_delete_writes_no_other_info_line(self, caplog, monkeypatch) -> None:
        h, job = _harness_with(_DeletingIO), _job()
        monkeypatch.setattr(_DeletingIO, "deleting", {job.connector_id})
        h.seed(job)
        end = await self._end(h, job, caplog)
        assert (end.error_type, end.stage_outcome) == ("StageHeldForDelete", "paused")
        assert self._info_and_up(caplog) == ["index.end"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("failure", "has_text"), _SWALLOWED, ids=["plain", "content"])
    async def test_a_failed_follow_up_is_one_warning_and_no_stack(self, caplog, failure, has_text) -> None:
        h, job = _Harness(), _job()

        async def on_settled(j: StageJob, record_ids: object, status: ProgressStatus) -> None:
            raise failure()

        h.handler = StageJobHandler(
            h.registry, h.states, h.headlines, h.coordinator, StubIO,
            logger=logging.getLogger("t"), worker_id="w1", clock_ms=h.clock, on_headline_settled=on_settled,
        )
        h.seed(job)
        h.stage.result = StageResult(outcome=StageOutcome.FAILED, reason="bad input")
        end = await self._end(h, job, caplog)
        assert (end.outcome, end.stage_outcome) == ("failure", "failed")
        (line,) = [r for r in caplog.records if r.getMessage() == "stage.follow_up_failed"]
        assert (line.levelno, line.exc_info, hasattr(line, "error_message")) == (logging.WARNING, None, has_text)
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == ["stage.follow_up_failed", "index.end"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("failure", "has_text"), _SWALLOWED, ids=["plain", "content"])
    async def test_a_dead_lettered_job_that_cannot_be_failed_is_one_warning(self, caplog, failure, has_text) -> None:
        h, job = _Harness(), _job()
        h.seed(job)
        h.states.cas = AsyncMock(side_effect=failure())  # type: ignore[method-assign]
        message = StreamMessage(eventType="stageJob", payload=job.model_dump(mode="json", by_alias=True))
        with caplog.at_level(logging.DEBUG):
            await h.handler.on_message_abandoned(message, reason="transient error", attempts=3)
        (line,) = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert (line.getMessage(), line.levelno, hasattr(line, "error_message")) == ("stage.abandon_failed", logging.WARNING, has_text)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ran", [True, False], ids=["after_a_failed_run", "never_ran"])
    async def test_an_abandoned_job_notes_no_stage_outcome_of_its_own(self, caplog, ran) -> None:
        """The sink runs inside the delivery's timeline: abandoning must not add or overwrite stage_outcome."""
        from app.utils import indexing_timing as timing

        h, job = _Harness(), _job()
        h.seed(job)
        h.stage.result = StageResult(outcome=StageOutcome.FAILED, reason="bad input")
        message = StreamMessage(eventType="stageJob", payload=job.model_dump(mode="json", by_alias=True))
        timeline, token = timing.begin_record(None, "stageJob", "light")
        if ran:
            with pytest.raises(StageFailed):
                await h.deliver(job)
        await h.handler.on_message_abandoned(message, reason="terminal error", attempts=1)
        assert timeline.facts.get("stage_outcome") == ("failed" if ran else None)
        timing.end_record(timeline, token, outcome="failed", logger=logging.getLogger("t.consumer"))


# --- the follower hook ---------------------------------------------------------------


class _FollowerHarness(_Harness):
    """The worker with the follower publisher on a fake broker, and the coordinator's sweep wired to it."""

    def __init__(self) -> None:
        super().__init__()
        from app.modules.pipeline.followers import FollowerPublisher

        self.publisher = FollowerPublisher(self.producer, self.states, logger=logging.getLogger("t"), clock_ms=self.clock)  # type: ignore[arg-type]
        self.handler = StageJobHandler(
            self.registry, self.states, self.headlines, self.coordinator, StubIO,
            logger=logging.getLogger("t"), worker_id="w1", clock_ms=self.clock, followers=self.publisher,
        )
        self.coordinator._followers = self.publisher

    def follower_jobs(self) -> list[dict[str, object]]:
        return self.producer.jobs("pipeline-followers")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result, status, superseded",
    [
        (StageResult(outcome=StageOutcome.COMPLETED), ProgressStatus.COMPLETED, False),
        (StageResult(outcome=StageOutcome.SKIPPED, reason="nothing"), ProgressStatus.SKIPPED, False),
        (StageResult(outcome=StageOutcome.STALE), ProgressStatus.SKIPPED, True),
    ],
    ids=["completed", "skipped", "stale"],
)
async def test_the_terminal_cas_writes_followers_due_and_one_follower_job_is_published(
    result: StageResult, status: ProgressStatus, superseded: bool
) -> None:
    h, job = _FollowerHarness(), _job()
    h.seed(job)
    h.stage.result = result
    await h.deliver(job)
    state = h.state(job)
    assert state.status is status and state.superseded is superseded
    assert state.followers_due is True and state.followers_after_key is None
    jobs = h.follower_jobs()
    assert len(jobs) == 1  # one job, and the worker did nothing else in the stage slot
    assert (jobs[0]["stage"], jobs[0]["rev"], jobs[0]["row"], jobs[0]["attempt"], jobs[0]["afterKey"]) == (
        "classify", "rev-a", True, state.attempt, ""
    )


@pytest.mark.asyncio
async def test_publishing_does_not_clear_followers_due() -> None:  # M31
    h, job = _FollowerHarness(), _job()
    h.seed(job)
    await h.deliver(job)
    assert len(h.follower_jobs()) == 1 and h.state(job).followers_due is True


@pytest.mark.asyncio
async def test_a_failed_run_publishes_a_follower_job() -> None:
    h, job = _FollowerHarness(), _job()
    h.seed(job)
    h.stage.result = StageResult(outcome=StageOutcome.FAILED, reason="rejected")
    with contextlib.suppress(StageFailed):
        await h.deliver(job)
    assert h.state(job).status is ProgressStatus.FAILED and h.state(job).followers_due is True
    assert len(h.follower_jobs()) == 1


@pytest.mark.asyncio
async def test_an_unchanged_redelivery_publishes_again() -> None:
    h, job = _FollowerHarness(), _job()
    h.seed(job, ProgressStatus.COMPLETED, fingerprint=h.expected_fingerprint(job), followers_due=False)
    await h.deliver(job)
    assert h.stage.runs == 0 and h.state(job).followers_due is True and len(h.follower_jobs()) == 1


@pytest.mark.asyncio
async def test_a_dead_lettered_job_publishes_a_follower_job() -> None:  # M22
    h, job = _FollowerHarness(), _job()
    h.seed(job, ProgressStatus.IN_PROGRESS, attempt=1)
    from app.services.messaging.config import StreamMessage as _SM

    await h.handler.on_message_abandoned(
        _SM(eventType="stageJob", payload=job.model_dump(mode="json", by_alias=True)), reason="poison", attempts=5
    )
    assert h.state(job).status is ProgressStatus.FAILED and h.state(job).followers_due is True
    assert len(h.follower_jobs()) == 1


@pytest.mark.asyncio
async def test_the_hook_runs_when_no_bound_record_is_left() -> None:  # M11
    h, job = _FollowerHarness(), _job()
    h.seed(job)
    h.headlines.moved_on = True
    await h.deliver(job)
    assert len(h.follower_jobs()) == 1


@pytest.mark.asyncio
async def test_a_publish_error_does_not_fail_the_delivery_and_the_flag_stands() -> None:
    h, job = _FollowerHarness(), _job()
    h.seed(job)
    h.producer.reject_next = 1
    await h.deliver(job)
    assert h.follower_jobs() == [] and h.state(job).followers_due is True


@pytest.mark.asyncio
async def test_other_stages_get_no_follower_job() -> None:
    h = _FollowerHarness()
    job = _job(stage="summary-embed")
    h.seed(job)
    await h.deliver(job)
    assert h.follower_jobs() == [] and h.state(job).followers_due is False


def test_the_follower_is_not_a_registered_stage() -> None:  # M29
    h = _FollowerHarness()
    assert h.registry.names() == ("classify", "summary-embed")
    assert not h.registry.has("pipeline-followers") and not h.registry.has("followers")


@pytest.mark.asyncio
async def test_the_coordinator_sweep_republishes_a_standing_followers_due_with_its_key() -> None:  # M28
    h, job = _FollowerHarness(), _job()
    h.seed(job, ProgressStatus.COMPLETED, followers_due=True, followers_after_key="copy-007", attempt=3, published_at_ms=None)
    h.clock.advance(11 * 60 * 1000)
    report = await h.coordinator.sweep(queued_older_than_ms=10 * 60 * 1000, limit=10)
    assert report.followers_republished == 1
    (sent,) = h.follower_jobs()
    assert (sent["afterKey"], sent["attempt"], sent["row"]) == ("copy-007", 3, True)
    # Published and marked: not republished again before the backstop.
    h.clock.advance(11 * 60 * 1000)
    assert (await h.coordinator.sweep(queued_older_than_ms=10 * 60 * 1000, limit=10)).followers_republished == 0


@pytest.mark.asyncio
async def test_the_chain_end_clear_is_fenced_on_the_attempt_and_the_key_it_read() -> None:  # M32
    h, job = _FollowerHarness(), _job()
    h.seed(job, ProgressStatus.COMPLETED, followers_due=True, attempt=2, followers_after_key="k1")
    key = job.state_key
    # A chain of attempt 1 (or one that read another key) cannot clear attempt 2's flag.
    assert not await h.states.followers_cas(key, expected_attempt=1, expected_after_key="k1", after_key=None, clear_due=True)
    assert not await h.states.followers_cas(key, expected_attempt=2, expected_after_key=None, after_key=None, clear_due=True)
    assert h.states.states[key].followers_due is True
    assert await h.states.followers_cas(key, expected_attempt=2, expected_after_key="k1", after_key=None, clear_due=True)
    assert h.states.states[key].followers_due is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, "", "   \n"], ids=["none", "empty", "blank"])
async def test_a_failed_stage_always_records_a_reason(fleet: FleetRedis, reason: str | None) -> None:
    """a stage that fails with no reason (an exception with no message, a blank string) left the record FAILED with
    nothing to read."""
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = StageResult(outcome=StageOutcome.FAILED, reason=reason)
    with pytest.raises(StageFailed) as failed:
        await h.deliver(job)
    assert str(failed.value).strip()
    assert (h.state(job).reason or "").strip() and h.state(job).status is ProgressStatus.FAILED
    assert (h.headlines.writes[-1][3] or "").strip() if len(h.headlines.writes[-1]) > 3 else True


@pytest.mark.asyncio
async def test_a_redelivery_before_the_due_time_waits_and_sends_nothing(fleet: FleetRedis) -> None:
    """The backoff is stored: a redelivery, a restart or a sweep that gets the job early waits the remainder, claims nothing
    and sends nothing; at the due time it runs."""
    from app.modules.pipeline.worker import StageInBackoff

    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _charged_pause()
    with pytest.raises(StageInBackoff) as first:
        await h.deliver(job)
    state = await h.pause_state(job)
    assert state is not None and state.due_ms > h.clock() and first.value.pauses_consumer is False
    attempt = h.state(job).attempt
    for _ in range(3):
        h.clock.advance(1000)
        with pytest.raises(StageInBackoff) as early:
            await h.deliver(job, early=True)
        assert early.value.delay_s > 0
    assert h.stage.runs == 1 and h.state(job).attempt == attempt, "nothing was claimed or sent"
    h.clock.advance(state.due_ms - h.clock() + 1)
    with pytest.raises(StagePaused):
        await h.deliver(job, early=True)
    assert h.stage.runs == 2


@pytest.mark.asyncio
async def test_a_hang_cut_off_by_the_stages_own_deadline_is_a_send(fleet: FleetRedis) -> None:
    """a request our own sibling cancels is not a send, but one the stage's deadline cuts off while it never answers is
    (else a hang would loop for ever without ever being counted)."""
    from app.services.llm_gateway import wire
    from app.services.llm_gateway.gateway import LLMGateway

    class Hanging(ClassifyStage):
        budget_s = 0.2

        async def run(self, job: StageJob, io: StageIO) -> StageResult:
            async def make() -> None:
                wire.note_request_sent()
                await asyncio.sleep(60)

            await LLMGateway(2).call(make, provider="Chat:m@host")
            return StageResult(outcome=StageOutcome.COMPLETED)

    h, job = _BudgetHarness(fleet), _job()
    _with_stage(h, Hanging())
    h.seed(job)
    with pytest.raises(StageRetry):
        await h.deliver(job)
    state = await h.pause_state(job)
    assert state is not None and state.sends == 1


def _shared(vrid: str, **overrides: object) -> StageJob:
    return _job(virtual_record_id=vrid, text_digest="same-text", blocks_digest="same-blocks", **overrides)


def test_the_budget_key_is_the_content_not_the_record() -> None:
    """identical content under another virtual record id (an update that mints a new one, the N:1 split, a replaced
    copy, an MD5 duplicate) is the same budget; another org, stage, stage version or content is not."""
    base = _shared("vr-1")
    assert _shared("vr-2").budget_key == base.budget_key
    assert _shared("vr-3", rev="rev-b").budget_key == base.budget_key
    assert _shared("vr-1", org_id="org-2").budget_key != base.budget_key
    assert _shared("vr-1", stage_version=2).budget_key != base.budget_key
    assert _job(virtual_record_id="vr-1", text_digest="other", blocks_digest="same-blocks").budget_key != base.budget_key
    assert _job(virtual_record_id="vr-1", text_digest="same-text", blocks_digest="other").budget_key != base.budget_key
    assert len(base.budget_key) == 65 and base.budget_key.startswith("b")
    assert base.state_key != _shared("vr-2").state_key, "the stage states stay per record"


@pytest.mark.asyncio
async def test_a_poison_document_gets_three_sends_in_all_across_fresh_virtual_record_ids(fleet: FleetRedis) -> None:
    """nine deliveries, each under a fresh virtual record id (and the same content), put exactly 3 requests on the
    wire in all; the rest end FAILED with the reason, sending nothing. (Before: 9 deliveries made 9 sends.)"""
    h = _BudgetHarness(fleet)
    h.stage.result = _charged_pause(chargeable=False)
    outcomes = []
    for i in range(9):
        job = _shared(f"vr-fresh-{i}")
        h.seed(job)
        try:
            await h.deliver(job)
        except StagePaused:
            outcomes.append("paused")
        except StageFailed as failed:
            assert str(failed).strip()
            outcomes.append("failed")
    assert h.stage.runs == 3, outcomes
    assert outcomes[3:] == ["failed"] * 6


@pytest.mark.asyncio
async def test_identical_content_in_another_org_or_changed_content_has_its_own_budget(fleet: FleetRedis) -> None:
    h = _BudgetHarness(fleet)
    h.stage.result = _charged_pause(chargeable=False)
    for i in range(3):
        job = _shared(f"vr-{i}")
        h.seed(job)
        with contextlib.suppress(StagePaused, StageFailed):
            await h.deliver(job)
    assert h.stage.runs == 3
    for other in (_shared("vr-x", org_id="org-2"), _job(virtual_record_id="vr-y", text_digest="changed", blocks_digest="same-blocks")):
        h.seed(other)
        with pytest.raises(StagePaused):
            await h.deliver(other)
    assert h.stage.runs == 5


@pytest.mark.asyncio
async def test_a_reset_budget_is_not_final_for_the_job_it_revives(fleet: FleetRedis) -> None:
    """A spent budget a hold redrive revives (``RESET``) runs again: the state the job is judged on does not keep ``final``
    (else the next check failed the job at once, without a send)."""
    h, job = _BudgetHarness(fleet, recovery_epochs=1), _job()
    scope = f"{_PK}:{_CLS}"
    h.seed(job, ProgressStatus.QUEUED)
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=3, sends=3, scope=scope))
    await h.store.finalize(job.budget_key, "hold-1", job.state_key)
    await h.store.add_redrives(scope, [job.state_key], episode="hold-1")
    assert await h.judge.spent(job, await h.pause_state(job)) is None, "the redrive of its own hold revives it"
    state = await h.pause_state(job)
    assert state is not None and (state.final, state.sends, state.epochs) == (False, 0, 1)


@pytest.mark.asyncio
async def test_a_reclaimed_run_cannot_finalize_or_commit_into_a_reset_budget(fleet: FleetRedis) -> None:
    """A forced reset fences off the state's runs up to the attempt it was claimed at: a reclaimed run that wakes later and
    reaches its verdict commits nothing and finalizes nothing."""
    h, job = _BudgetHarness(fleet), _job()
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), charged=3, sends=3))
    await h.store.reset(job.budget_key, attempt=2, run_prefix=f"{job.state_key}@")
    assert await h.pause_state(job) is None
    assert await h.judge.judge(job, _charged_pause(chargeable=False, requests=1), attempt=2) is None, "fenced: no verdict"
    assert await h.pause_state(job) is None, "a stale run created no budget"
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), sends=1))
    await h.judge.finalize(job, attempt=2)
    state = await h.pause_state(job)
    assert state is not None and not state.final, "a stale run did not finalize the fresh budget"
    await h.judge.finalize(job, attempt=3)
    state = await h.pause_state(job)
    assert state is not None and state.final, "a run after the reset does"
    await h.judge.judge(job, _charged_pause(chargeable=False, requests=1), attempt=3)  # a later attempt still writes


@pytest.mark.asyncio
async def test_a_run_reserves_only_once_the_stored_due_time_has_passed(fleet: FleetRedis) -> None:
    """The due time is checked in the reservation itself: another record of the same content stored a later one after this
    run read the budget, so the reservation is refused and nothing is reserved."""
    from app.modules.pipeline.pause_store import BackoffNotElapsed

    h, job = _BudgetHarness(fleet), _job()
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), sends=1))
    await h.store.set_due(job.budget_key, h.clock() + 5_000)
    with pytest.raises(BackoffNotElapsed) as early:
        await h.judge.reserve(job, attempt=1, stale_ms=60_000)
    assert 4.9 <= early.value.wait_s <= 5.0
    h.clock.advance(5_001)
    assert await h.judge.reserve(job, attempt=1, stale_ms=60_000) == 1


@pytest.mark.asyncio
async def test_a_refusal_reached_before_a_forced_reset_does_not_finalize_the_fresh_budget(fleet: FleetRedis) -> None:
    """Worker-level interleaving: a copy reads the spent budget in its pre-run check, the user's forced reindex deletes it, a
    sibling copy's first write creates a fresh one, and the first worker's finalize arrives last."""
    h, job = _BudgetHarness(fleet), _job()
    await h.judge.judge(job, _charged_pause(chargeable=False, requests=3), attempt=1)
    seen = await h.judge.prior(job)  # what the pre-run check read
    assert seen is not None and seen.gen
    await h.store.reset(job.budget_key, attempt=1, run_prefix=f"{job.state_key}@")
    sibling = _job(virtual_record_id="vr-sibling", text_digest=job.text_digest, blocks_digest=job.blocks_digest)
    await h.judge.judge(sibling, _charged_pause(chargeable=False, requests=1), attempt=1)  # creates the fresh budget
    await h.judge.finalize(job, attempt=5, gen=seen.gen)
    fresh = await h.pause_state(job)
    assert fresh is not None and fresh.sends == 1 and not fresh.final


@pytest.mark.asyncio
async def test_a_run_whose_commit_failed_keeps_its_reservation_when_it_completes(
    fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run made failed sends and then completed, but the store failed to commit them. Releasing its reservation anyway
    would make the budget forget them; the reservation stays (it goes stale and then counts as fully spent). Three runs hold
    the three sends; with the first one's commit failing, a fourth still gets none."""
    h, job = _BudgetHarness(fleet), _job()
    runs = [_job(virtual_record_id=f"vr-run-{i}", text_digest=job.text_digest, blocks_digest=job.blocks_digest) for i in range(3)]
    for i, run in enumerate(runs, start=1):
        assert await h.judge.reserve(run, attempt=i, stale_ms=60_000) == 1
    from app.services.llm_gateway.gateway import JobTrace

    trace = JobTrace()
    trace.meter.failed = 1

    async def down(self, *args, **kwargs):  # noqa: ANN202
        raise PauseStoreUnavailable("redis blinked")

    monkeypatch.setattr(PauseStore, "apply", down)
    assert await h.judge.commit(runs[0], attempt=1, trace=trace) is None
    monkeypatch.undo()
    # the process restarts between the failed commit and the release: a fresh judge, no memory of the failure
    restarted = PauseJudge(h.store, clock_ms=h.clock, limits=PauseLimits())
    await restarted.release(runs[0], attempt=1)  # the run completes and cleans up
    assert await h.judge.reserve(job, attempt=9, stale_ms=60_000) == 0, "its reservation still holds a send"
    # a run whose commit succeeded releases normally
    await h.judge.commit(runs[1], attempt=2, trace=trace)
    await h.judge.release(runs[1], attempt=2)
    state = await h.pause_state(job)
    assert state is not None and state.sends == 1


@pytest.mark.asyncio
async def test_a_reservation_that_was_never_committed_goes_stale_and_stops_holding_the_cap(fleet: FleetRedis) -> None:
    """A run that crashed before its commit (nothing recorded) leaves its reservation: it holds a send for twice the stage's
    budget, then counts as spent once, and no longer blocks anyone beyond that."""
    h, job = _BudgetHarness(fleet), _job()
    stale_ms = 10_000
    assert await h.judge.reserve(job, attempt=1, stale_ms=stale_ms) == 1
    other = _job(virtual_record_id="vr-b", text_digest=job.text_digest, blocks_digest=job.blocks_digest)
    assert await h.judge.reserve(other, attempt=1, stale_ms=stale_ms) == 1, "one send held, two left"
    await h.judge.release(job, attempt=1)  # nothing to release: the crashed run never got this far; and a late release keeps it
    h.clock.advance(stale_ms + 1)
    third = _job(virtual_record_id="vr-c", text_digest=job.text_digest, blocks_digest=job.blocks_digest)
    assert await h.judge.reserve(third, attempt=1, stale_ms=stale_ms) == 1
    state = await h.pause_state(job)
    assert state is not None and state.sends == 2, "both stale reservations were committed as spent, once"
    h.clock.advance(stale_ms + 1)
    fourth = _job(virtual_record_id="vr-d", text_digest=job.text_digest, blocks_digest=job.blocks_digest)
    assert await h.judge.reserve(fourth, attempt=1, stale_ms=stale_ms) == 0, "all three sends are spent"
    state = await h.pause_state(job)
    assert state is not None and state.sends == 3, "each stale reservation became a spent send exactly once"
    runs = await fleet.client().hlen(h.store._runs_key(job.budget_key))
    assert runs == 1, "only the fourth's own (zero) reservation is left: nothing stale holds the cap"


# --- a store outage behind a paid model call: the reason it fails with, and the work it keeps ---------------------------

_STORE = "vector or graph database"


def _store_pause(output: str | None = "kept-classification") -> StageResult:
    return StageResult(
        outcome=StageOutcome.PAUSED, reason="Entity resolution deferred: lookup could not run", sent=False,
        waited_for=_STORE, output=output,
    )


@pytest.mark.asyncio
async def test_a_store_outage_that_reaches_the_wall_fails_naming_the_store(fleet: FleetRedis) -> None:
    """The wake that crosses 24 h is refused before it runs (``PauseJudge.spent``): its reason comes from the note the
    last pause stored, not from the model."""
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _store_pause(output=None)
    elapsed_h = 0
    with pytest.raises(StagePaused):
        await h.deliver(job)
    while True:
        h.clock.advance(3_600_000)
        elapsed_h += 1
        try:
            await h.deliver(job)
        except StagePaused:
            assert elapsed_h < 24
            continue
        except StageFailed as failed:
            assert str(failed).startswith(f"The {_STORE} was unavailable for 24 h"), str(failed)
            assert "model" not in str(failed).lower()
            break
    runs_before_the_wall = h.stage.runs
    assert elapsed_h == 24 and runs_before_the_wall == 24


@pytest.mark.asyncio
async def test_a_paused_output_is_resumed_on_the_next_wake_instead_of_run_again(fleet: FleetRedis) -> None:
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _store_pause()
    with pytest.raises(StagePaused):
        await h.deliver(job)
    resume = AsyncMock(return_value=StageResult(outcome=StageOutcome.COMPLETED, output="kept-classification"))
    h.stage.resume_paused = resume  # type: ignore[attr-defined]
    h.clock.advance(60_000)
    await h.deliver(job)
    assert h.stage.runs == 1
    assert resume.await_args is not None and resume.await_args.args[2] == "kept-classification"
    assert h.state(job).status is ProgressStatus.COMPLETED
    # The budget is the content's and outlives the completion (only a reindex starts it over): it holds no spent send, and the output it kept
    # is valid only for the fingerprint it was kept for, so no other run can use it for different work.
    state = await h.pause_state(job)
    assert state is not None and (state.sends, state.charged) == (0, 0)
    assert state.kept_output == "" and state.kept_fingerprint == "", "the kept output is dropped when the run completes"


@pytest.mark.asyncio
async def test_completing_drops_the_kept_output_but_keeps_the_send_counts_and_the_cap(fleet: FleetRedis) -> None:
    """A run that sent twice and paused (keeping an output) and then completes: the output goes, the 2 sends stay, and a later
    run of the same content still has only the one send the cap leaves."""
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    await h.store.put(job.budget_key, PauseState(since_ms=h.clock(), sends=2))
    h.stage.result = _store_pause()
    with pytest.raises(StagePaused):
        await h.deliver(job)
    before = await h.pause_state(job)
    assert before is not None and before.kept_output and before.sends == 2
    h.stage.resume_paused = AsyncMock(return_value=StageResult(outcome=StageOutcome.COMPLETED, output="done"))  # type: ignore[attr-defined]
    h.clock.advance(600_000)
    await h.deliver(job)
    after = await h.pause_state(job)
    assert after is not None and after.sends == 2 and after.kept_output == "" and after.kept_fingerprint == ""
    other = _job(virtual_record_id="vr-later", text_digest=job.text_digest, blocks_digest=job.blocks_digest)
    assert await h.judge.reserve(other, attempt=1, stale_ms=60_000) == 1, "one send left, not three"


@pytest.mark.asyncio
async def test_a_kept_output_is_not_used_once_the_fingerprint_changed(fleet: FleetRedis) -> None:
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _store_pause()
    with pytest.raises(StagePaused):
        await h.deliver(job)
    h.stage.resume_paused = AsyncMock()  # type: ignore[attr-defined]
    h.stage.config = "model-b"  # another model: the kept classification is not this run's
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    h.clock.advance(60_000)
    await h.deliver(job)
    assert h.stage.runs == 2 and h.stage.resume_paused.await_count == 0  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_forced_run_starts_over_without_the_kept_output(fleet: FleetRedis) -> None:
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _store_pause()
    with pytest.raises(StagePaused):
        await h.deliver(job)
    h.stage.resume_paused = AsyncMock()  # type: ignore[attr-defined]
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    await h.deliver(job.model_copy(update={"force": True}))
    assert h.stage.runs == 2 and h.stage.resume_paused.await_count == 0  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_a_kept_output_the_stage_cannot_use_runs_the_stage(fleet: FleetRedis) -> None:
    h, job = _BudgetHarness(fleet), _job()
    h.seed(job)
    h.stage.result = _store_pause()
    with pytest.raises(StagePaused):
        await h.deliver(job)
    h.stage.resume_paused = AsyncMock(return_value=None)  # type: ignore[attr-defined]
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    h.clock.advance(60_000)
    await h.deliver(job)
    assert h.stage.runs == 2 and h.stage.resume_paused.await_count == 1  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_the_pause_note_is_replaced_by_each_pause_and_left_by_other_commits(fleet: FleetRedis) -> None:
    from app.modules.pipeline.pause_budget import PauseNote

    store, key = PauseStore(), "vr-note:rev:classify"
    common = {"sends": 0, "charged": 0, "trials": 0, "since_ms": 1, "ledger_at_since": 0}
    await store.apply(key, attempt=1, note=PauseNote(waited_for=_STORE, kept_fingerprint="fp", kept_output="o"), **common)
    kept = await store.apply(key, attempt=2, create=False, **common)  # a run that did not pause
    assert kept is not None and (kept.waited_for, kept.kept_for("fp"), kept.kept_for("other")) == (_STORE, "o", None)
    cleared = await store.apply(key, attempt=3, note=PauseNote(), **common)  # a model pause: nothing kept
    assert cleared is not None and (cleared.waited_for, cleared.kept_output) == ("", "")


@pytest.mark.asyncio
async def test_a_budget_written_before_the_note_existed_reads_as_a_model_pause(fleet: FleetRedis) -> None:
    store, key = PauseStore(), "vr-old:rev:classify"
    await store.put(key, PauseState(since_ms=5, sends=2))
    state = await store.get(key)
    assert state is not None and (state.sends, state.waited_for, state.kept_for("fp")) == (2, "", None)


@pytest.mark.asyncio
async def test_failed_sends_before_a_store_pause_are_counted(fleet: FleetRedis) -> None:
    """A model request failed and a retry answered, then the save's lookup found the store down: the pause carries no
    counts of its own (it is not about the model), so the run's trace is committed and the two failed sends count."""
    h, job = _BudgetHarness(fleet), _job()
    stage = _SpendingStage(failed=2, result=_store_pause())
    _with_stage(h, stage)
    h.seed(job)
    with pytest.raises(StagePaused):
        await h.deliver(job)
    state = await h.pause_state(job)
    assert state is not None and state.sends == 2 and state.waited_for == _STORE
    assert state.kept_for(h.expected_fingerprint(job)) == "kept-classification"


@pytest.mark.asyncio
async def test_the_stage_worker_still_lets_an_ordinary_store_failure_reach_the_consumer() -> None:
    from app.exceptions.indexing_exceptions import VectorStoreError

    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.result = VectorStoreError("Failed to store documents in vector store", details={"error": "boom"})
    with pytest.raises(VectorStoreError):
        await h.deliver(job)


def _refusing_run(h: _Harness, result: StageResult, kind: GatewayPolicyKind) -> None:
    """The stage's model call is refused by the gateway (as the identity hook records it), then the stage asks to retry."""
    async def run(job: StageJob, io: StageIO) -> StageResult:
        record_refusal(GatewayPolicyError(kind, 403), "background")
        return result

    h.stage.run = run  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_a_model_access_refusal_fails_at_once_instead_of_retrying() -> None:
    from app.modules.pipeline.worker import MODEL_ACCESS_REFUSED

    h, job = _Harness(), _job()
    h.seed(job)
    _refusing_run(h, StageResult(outcome=StageOutcome.RETRY, reason="Classification failed: 403"), GatewayPolicyKind.MODEL_ACCESS)
    with pytest.raises(StageFailed):
        await h.deliver(job)
    state = h.state(job)
    assert state.status is ProgressStatus.FAILED
    assert state.reason is not None and state.reason.startswith(MODEL_ACCESS_REFUSED) and "Classification failed: 403" in state.reason


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [True, False], ids=["after-a-model-access-refusal", "plain"])
async def test_a_run_past_its_budget_fails_only_after_a_model_access_refusal(refused: bool) -> None:
    """The gateway records a refusal before it settles with the fleet, so the stage's deadline can cut the run after it."""
    from app.modules.pipeline.worker import MODEL_ACCESS_REFUSED

    h, job = _Harness(), _job()
    h.seed(job)
    h.stage.budget_s = 0.01

    async def run(job: StageJob, io: StageIO) -> StageResult:
        if refused:
            record_refusal(GatewayPolicyError(GatewayPolicyKind.MODEL_ACCESS, 403), "background")
        await asyncio.sleep(0.2)
        return StageResult(outcome=StageOutcome.COMPLETED)

    h.stage.run = run  # type: ignore[method-assign]
    with pytest.raises(StageFailed if refused else StageRetry):
        await h.deliver(job)
    state = h.state(job)
    assert state.reason is not None and "budget" in state.reason
    assert state.reason.startswith(MODEL_ACCESS_REFUSED) is refused


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", [True, False], ids=["after-a-model-access-refusal", "plain"])
async def test_a_failure_raised_out_of_the_stage_fails_only_after_a_model_access_refusal(refused: bool) -> None:
    """A write that embeds re-raises the refusal instead of returning a result; it must not be queued and sent again."""
    from app.modules.pipeline.worker import MODEL_ACCESS_REFUSED

    h, job = _Harness(), _job()
    h.seed(job)

    async def run(job: StageJob, io: StageIO) -> StageResult:
        if refused:
            record_refusal(GatewayPolicyError(GatewayPolicyKind.MODEL_ACCESS, 403), "background")
        raise RuntimeError("the summary's embedding was refused")

    h.stage.run = run  # type: ignore[method-assign]
    with pytest.raises(StageFailed if refused else RuntimeError):
        await h.deliver(job)
    state = h.state(job)
    if refused:
        assert state.status is ProgressStatus.FAILED
        assert state.reason is not None and state.reason.startswith(MODEL_ACCESS_REFUSED) and "RuntimeError" in state.reason
    else:
        assert state.status is ProgressStatus.QUEUED


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["BUDGET", "RATE_LIMIT"])
async def test_a_budget_or_rate_limit_refusal_still_retries(kind: str) -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    _refusing_run(h, StageResult(outcome=StageOutcome.RETRY, reason="LLM failed"), GatewayPolicyKind[kind])
    with pytest.raises(StageRetry):
        await h.deliver(job)
    assert h.state(job).status is ProgressStatus.QUEUED


@pytest.mark.asyncio
@pytest.mark.parametrize("escapes", [False, True], ids=["handled-by-a-fallback", "escapes-the-fallback"])
async def test_a_refusal_a_fallback_handled_does_not_fail_a_later_retry(escapes: bool) -> None:
    """Entity resolution falls back when its model is refused; the stage then retries for another reason."""
    from app.services.model_identity.errors import recovered_refusals

    h, job = _Harness(), _job()
    h.seed(job)

    async def run(job: StageJob, io: StageIO) -> StageResult:
        try:
            with recovered_refusals():
                record_refusal(GatewayPolicyError(GatewayPolicyKind.MODEL_ACCESS, 403), "background")
                if escapes:
                    raise RuntimeError("refused")
        except RuntimeError:
            pass
        return StageResult(outcome=StageOutcome.RETRY, reason="record lease busy")

    h.stage.run = run  # type: ignore[method-assign]
    with pytest.raises(StageFailed if escapes else StageRetry):
        await h.deliver(job)


@pytest.mark.asyncio
async def test_a_refusal_in_an_earlier_run_does_not_fail_the_next_one() -> None:
    h, job = _Harness(), _job()
    h.seed(job)
    _refusing_run(h, StageResult(outcome=StageOutcome.RETRY, reason="403"), GatewayPolicyKind.MODEL_ACCESS)
    with pytest.raises(StageFailed):
        await h.deliver(job)
    other = _job(virtual_record_id="vr-2")
    h.seed(other)
    del h.stage.run  # back to the fake stage's own run
    h.stage.result = StageResult(outcome=StageOutcome.RETRY, reason="LLM returned nothing")
    with pytest.raises(StageRetry):
        await h.deliver(other)


# --- a pause whose budget store cannot be written: the paid output is kept on the stage state ----------------------------


def _save_refusals() -> dict[str, BaseException]:
    """What each pause path of a classify save meets after the model call was paid for."""
    import httpx
    import openai

    from app.exceptions.indexing_exceptions import (
        EntityLookupStoreUnavailableError,
        EntityLookupUnavailableError,
    )
    from app.services.llm_gateway.wire import SendAllowanceSpent

    request = httpx.Request("POST", "http://gateway/v1/embeddings")
    body = {"type": "budget_exceeded", "message": "budget exceeded: 1 >= 1 dollars"}
    budget = openai.APIStatusError("Error code: 402", response=httpx.Response(402, json=body, request=request), body=body)
    lookup = EntityLookupUnavailableError("Entity lookup 'candidates' could not run")
    lookup.__cause__ = budget
    allowance = openai.APIConnectionError(request=request)
    allowance.__cause__ = SendAllowanceSpent("the sends are used")
    return {
        "store outage": EntityLookupStoreUnavailableError("Entity lookup 'candidates' could not run"),
        "budget refusal of the lookup": lookup,
        "budget refusal of the save": budget,
        "send allowance used": allowance,
    }


def _break_pause_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down(self, *args, **kwargs):  # noqa: ANN202
        raise PauseStoreUnavailable("redis blinked")

    monkeypatch.setattr(PauseStore, "apply", down)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(_save_refusals()))
async def test_a_paid_classification_survives_a_pause_the_budget_store_could_not_save(
    path: str, fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.modules.pipeline.stages.classify import ClassifyStage as RealClassifyStage
    from tests.unit.modules.pipeline.test_classify_stage import _IO

    h, job, real, io = _BudgetHarness(fleet), _job(), RealClassifyStage(), _IO()
    h.seed(job)
    h.stage.run = lambda job, _io: real.run(job, io)  # type: ignore[method-assign,assignment,return-value]
    h.stage.resume_paused = lambda job, _io, output: real.resume_paused(job, io, output)  # type: ignore[attr-defined]
    io.save_error = _save_refusals()[path]
    with monkeypatch.context() as broken:
        _break_pause_writes(broken)
        with pytest.raises(StagePaused):
            await h.deliver(job)
    paused = h.state(job)
    assert paused.status is ProgressStatus.PAUSED
    assert paused.output is None, "a paused output is never the revision's finished output"

    io.save_error = None
    h.clock.advance(3_600_000)
    await h.deliver(job)
    assert io.classified == 1, "the classification already paid for is saved, not bought again"
    assert len(io.saved) == 1
    assert paused.paused_output
    done = h.state(job)
    assert done.status is ProgressStatus.COMPLETED and done.output
    assert (done.paused_output, done.paused_fingerprint) == (None, None), "dropped once the run completes"


async def _paused_on_the_state(h: _BudgetHarness, job: StageJob, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    h.seed(job)
    h.stage.result = _store_pause()
    with monkeypatch.context() as broken:
        _break_pause_writes(broken)
        with pytest.raises(StagePaused):
            await h.deliver(job)
    assert h.state(job).paused_output == "kept-classification"
    resume = AsyncMock(return_value=StageResult(outcome=StageOutcome.COMPLETED, output="done"))
    h.stage.resume_paused = resume  # type: ignore[attr-defined]
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    h.clock.advance(3_600_000)
    return resume


@pytest.mark.asyncio
async def test_an_output_kept_on_the_state_is_not_used_once_the_fingerprint_changed(
    fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, job = _BudgetHarness(fleet), _job()
    resume = await _paused_on_the_state(h, job, monkeypatch)
    h.stage.config = "model-b"
    await h.deliver(job)
    assert h.stage.runs == 2 and resume.await_count == 0


@pytest.mark.asyncio
async def test_a_forced_run_drops_the_output_kept_on_the_state(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    h, job = _BudgetHarness(fleet), _job()
    resume = await _paused_on_the_state(h, job, monkeypatch)
    h.stage.result = StageResult(outcome=StageOutcome.RETRY, reason="busy")
    with pytest.raises(StageRetry):
        await h.deliver(job.model_copy(update={"force": True}))
    assert h.stage.runs == 2 and h.state(job).paused_output is None, "a later unforced run must not pick it up"
    h.stage.result = StageResult(outcome=StageOutcome.COMPLETED)
    h.clock.advance(3_600_000)
    await h.deliver(job)
    assert h.stage.runs == 3 and resume.await_count == 0


@pytest.mark.asyncio
async def test_an_output_kept_on_the_state_is_not_used_for_another_record(
    fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Identical content shares a pause budget; the state is one record revision's own."""
    h, job = _BudgetHarness(fleet), _job()
    resume = await _paused_on_the_state(h, job, monkeypatch)
    twin = _job(virtual_record_id="vr-twin", text_digest=job.text_digest, blocks_digest=job.blocks_digest)
    h.seed(twin)
    await h.deliver(twin)
    assert h.stage.runs == 2 and resume.await_count == 0
    assert h.state(job).paused_output == "kept-classification"


@pytest.mark.asyncio
async def test_a_pause_the_budget_store_saves_keeps_nothing_on_the_state(
    fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store is the usual place: once it can be written again, the copy an earlier pause left on the state goes."""
    h, job = _BudgetHarness(fleet), _job()
    resume = await _paused_on_the_state(h, job, monkeypatch)
    resume.return_value = _store_pause()
    with pytest.raises(StagePaused):
        await h.deliver(job)
    budget = await h.pause_state(job)
    assert budget is not None and budget.kept_output == "kept-classification"
    assert (h.state(job).paused_output, h.state(job).paused_fingerprint) == (None, None)


@pytest.mark.asyncio
async def test_a_retry_leaves_the_output_kept_on_the_state_for_the_next_run(
    fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, job = _BudgetHarness(fleet), _job()
    resume = await _paused_on_the_state(h, job, monkeypatch)
    resume.return_value = StageResult(outcome=StageOutcome.RETRY, reason="the record is busy")
    with pytest.raises(StageRetry):
        await h.deliver(job)
    resume.return_value = StageResult(outcome=StageOutcome.COMPLETED, output="done")
    h.clock.advance(3_600_000)
    await h.deliver(job)
    assert h.stage.runs == 1 and resume.await_count == 2


@pytest.mark.asyncio
async def test_a_pause_with_no_output_leaves_the_one_on_the_state_while_the_store_is_down(
    fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, job = _BudgetHarness(fleet), _job()
    resume = await _paused_on_the_state(h, job, monkeypatch)
    resume.return_value = _store_pause(output=None)
    with monkeypatch.context() as broken:
        _break_pause_writes(broken)
        with pytest.raises(StagePaused):
            await h.deliver(job)
    assert h.state(job).paused_output == "kept-classification"


class _OneTurn:
    """A stage that lets one job work at a time, and says who asked for a turn and who works."""

    def __init__(self, h: _harness.WorkerHarness) -> None:
        turns, self.asked, self.working, self.go_on = asyncio.Semaphore(1), asyncio.Semaphore(0), [], asyncio.Event()
        self.began = asyncio.Event()
        outer, run = self, h.stage.run

        class Turn:
            async def __aenter__(self) -> None:
                outer.asked.release()
                await turns.acquire()

            async def __aexit__(self, *_: object) -> None:
                turns.release()

        async def first_waits(job: StageJob, io: object) -> StageResult:
            self.working.append(job.virtual_record_id)
            self.began.set()
            await self.go_on.wait()
            return await run(job, io)

        h.stage.turn = Turn
        h.stage.run = first_waits


def _two_jobs(h: _harness.WorkerHarness) -> tuple[StageJob, StageJob]:
    jobs = _job(virtual_record_id="vr-1"), _job(virtual_record_id="vr-2", record_ids=("rec-2",))
    for job in jobs:
        h.seed(job)
    return jobs


async def test_a_job_that_waits_for_its_turn_is_still_queued() -> None:
    """As many classify jobs are admitted as the model call cap may grow to, and fewer work: waiting for them is no run."""
    h = _Harness()
    stage, (first, second) = _OneTurn(h), _two_jobs(h)
    deliveries = [asyncio.create_task(h.deliver(j)) for j in (first, second)]
    await stage.asked.acquire()
    await stage.asked.acquire()
    await stage.began.wait()
    assert stage.working == ["vr-1"]
    assert (h.state(second).status, h.state(second).attempt) == (ProgressStatus.QUEUED, 0)
    stage.go_on.set()
    await asyncio.gather(*deliveries)
    assert [h.state(j).status for j in (first, second)] == [ProgressStatus.COMPLETED] * 2


async def test_a_job_that_never_gets_its_turn_is_handed_back_without_an_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.pipeline import worker

    h = _Harness()
    stage, (first, second) = _OneTurn(h), _two_jobs(h)
    working = asyncio.create_task(h.deliver(first))
    await stage.began.wait()
    monkeypatch.setattr(worker, "TURN_WAIT_MAX_S", 0.0)
    with pytest.raises(worker.StageTurnNotReached) as handed_back:
        await h.deliver(second)
    assert isinstance(handed_back.value, RequeueWithoutAttempt)
    assert (h.state(second).status, h.state(second).attempt) == (ProgressStatus.QUEUED, 0)
    stage.go_on.set()
    await working


def test_classify_takes_its_turn_from_the_cap_on_model_calls() -> None:
    from app.modules.pipeline.stages.classify import ClassifyStage
    from app.utils.concurrency import _indexing_llm_semaphore

    turn = ClassifyStage.turn(object())  # type: ignore[arg-type]
    jobs = _indexing_llm_semaphore().jobs
    with asyncio.Runner() as runner:
        runner.run(turn.__aenter__())
        assert jobs.in_use == 1
        runner.run(turn.__aexit__(None, None, None))
    assert jobs.in_use == 0
