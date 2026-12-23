"""A forced request (a user's "Force reindex", a redrive) asks a stage for one fresh run.

Its job may reach the worker several times: the sweep publishes a job that waits again, and a broker may deliver one twice.
Every copy carries the request's id. The run that answers it notes the id on the state as its last write, so a copy that comes
later is told from the job of a new request, and nothing else can answer or lose one.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.coordinator import (
    REPUBLISH_BACKSTOP_MS,
    StageBudgetResetError,
)
from app.modules.pipeline.models import Priority, StageJob, StageOutcome, StageResult
from app.modules.pipeline.pause_store import PauseStore, PauseStoreUnavailable
from app.modules.pipeline.worker import StageFailed, StagePaused
from app.services.messaging.config import StreamMessage
from tests.support.log_capture import logged_line
from tests.support.stage_worker_harness import BudgetHarness, WorkerHarness, make_job

if TYPE_CHECKING:
    from app.modules.pipeline.stage import StageIO
    from app.services.llm_gateway.fleet_redis import FleetRedis

COMPLETED = StageResult(outcome=StageOutcome.COMPLETED)
ENDS = pytest.mark.parametrize("ends", [StageOutcome.COMPLETED, StageOutcome.SKIPPED, StageOutcome.FAILED])


async def _request(h: WorkerHarness, job: StageJob) -> StageJob:
    """A user's forced request: the job the coordinator published for it."""
    assert await h.coordinator.redrive(job.view, "classify", priority=Priority.BULK, force=True) is not None
    return _copies(h)[-1]


def _copies(h: WorkerHarness) -> list[StageJob]:
    return [StageJob.model_validate(payload) for payload in h.producer.jobs("pipeline.classify")]


def _message(job: StageJob) -> StreamMessage:
    return StreamMessage(eventType="stageJob", payload=job.model_dump(mode="json", by_alias=True))


async def _deliver(h: WorkerHarness, job: StageJob) -> None:
    with contextlib.suppress(StageFailed):
        await h.deliver(job)


def _current(h: WorkerHarness) -> StageJob:
    """A job whose stage has completed and whose output is current: an ordinary delivery of it runs nothing."""
    job = make_job()
    h.seed(job, ProgressStatus.COMPLETED, fingerprint=h.expected_fingerprint(job))
    return job


@ENDS
async def test_a_job_the_sweep_sent_again_while_it_waited_runs_once(ends: StageOutcome) -> None:
    h, job = WorkerHarness(), make_job()
    await _request(h, job)
    for _ in range(3):  # a day behind a backlog
        h.clock.advance(REPUBLISH_BACKSTOP_MS + 1)
        assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 1
    copies = _copies(h)
    assert len(copies) == 4 and all(copy.force for copy in copies)
    assert len({copy.force_id for copy in copies}) == 1
    h.stage.result = StageResult(outcome=ends, reason="how it ended", record_view=job.view)
    for copy in copies:
        await _deliver(h, copy)
    assert h.stage.runs == 1

    again = await _request(h, job)
    assert again.force_id != copies[0].force_id
    await _deliver(h, again)
    assert h.stage.runs == 2, "a new request is a new run"


async def test_a_copy_left_over_does_not_run_on_a_claim_made_since() -> None:
    """A re-index claims the finished stage again, and the leftover copy is delivered before the job of that claim."""
    h, job = WorkerHarness(), make_job()
    left_over = await _request(h, job)
    await h.deliver(left_over)
    assert await h.coordinator.redrive(job.view, "classify", priority=Priority.BULK, force=False) is not None
    await h.deliver(left_over)
    assert h.stage.runs == 1 and h.state(job).status is ProgressStatus.COMPLETED


async def test_a_late_copy_of_an_earlier_request_does_not_run_once_a_later_one_is_answered_too() -> None:
    h, job = WorkerHarness(), make_job()
    requests = []
    for _ in range(2):
        requests.append(await _request(h, job))
        await h.deliver(requests[-1])
    assert h.stage.runs == 2 and h.state(job).force_answered == tuple(r.force_id for r in requests)
    for left_over in (*requests, *requests):
        await h.deliver(left_over)
    assert h.stage.runs == 2


async def test_a_state_remembers_the_latest_answers_only() -> None:
    h, job = WorkerHarness(), make_job()
    ids = []
    for _ in range(10):
        forced = await _request(h, job)
        await h.deliver(forced)
        ids.append(forced.force_id)
    assert h.state(job).force_answered == tuple(ids[-8:])


async def test_a_request_no_run_has_answered_still_runs_after_an_ordinary_claim() -> None:
    """A re-index claims the stage in between and finds the output current; only a fresh run answers the request."""
    h = WorkerHarness()
    job = _current(h)
    forced = await _request(h, job)
    await h.handler.on_message_abandoned(_message(forced), reason="max delivery attempts reached", attempts=3)
    assert await h.coordinator.redrive(job.view, "classify", priority=Priority.BULK, force=False) is not None
    await h.deliver(forced)
    assert h.stage.runs == 1 and h.state(job).force_answered == (forced.force_id,)


@pytest.mark.parametrize("ordinary_first", [True, False])
async def test_a_copy_from_before_the_request_neither_answers_nor_repeats_it(ordinary_first: bool) -> None:
    h = WorkerHarness()
    job = _current(h)
    forced = await _request(h, job)
    for copy in (job, forced) if ordinary_first else (forced, job):
        await h.deliver(copy)
    assert h.stage.runs == 1 and h.state(job).force_answered == (forced.force_id,)


async def test_an_older_copy_whose_record_is_gone_answers_nothing() -> None:
    """Copies of one content share the state, and an older job, forced or not, may name one that is gone or in the trash."""
    h, job = WorkerHarness(), make_job()
    earlier = await _request(h, job.model_copy(update={"record_ids": ("rec-gone",)}))
    await h.handler.on_message_abandoned(_message(earlier), reason="max delivery attempts reached", attempts=3)
    forced = await _request(h, job)
    h.stage.result = StageResult(outcome=StageOutcome.STALE)
    await h.deliver(earlier)
    assert h.state(job).superseded and h.state(job).force_answered == ()
    await h.deliver(earlier)  # forced again now that no claim stands, and it still does nothing
    assert h.state(job).force_answered == ()
    h.stage.result = COMPLETED
    await h.deliver(forced)
    assert h.state(job).status is ProgressStatus.COMPLETED and h.state(job).force_answered == (forced.force_id,)


async def test_an_older_copy_given_up_on_leaves_the_request_open() -> None:
    h = WorkerHarness()
    job = _current(h)
    forced = await _request(h, job)
    await h.handler.on_message_abandoned(_message(job), reason="envelope rejected: stale", attempts=1)
    assert h.state(job).status is ProgressStatus.FAILED
    await h.deliver(forced)
    assert h.stage.runs == 1 and h.state(job).status is ProgressStatus.COMPLETED


async def test_a_run_taken_for_dead_answers_its_own_request_and_not_one_made_since(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweep reclaimed the state and sent the job again, the job was given up on, and a new request claimed the state, all while the run went on."""
    h, job = WorkerHarness(), make_job()
    first = await _request(h, job)
    started, may_end, runs = asyncio.Event(), asyncio.Event(), []

    async def run_until_told(ran: StageJob, _io: StageIO) -> StageResult:
        runs.append(ran.force_id)
        started.set()
        await may_end.wait()
        return COMPLETED

    monkeypatch.setattr(h.stage, "run", run_until_told)
    async with asyncio.timeout(5):
        slow = asyncio.create_task(h.deliver(first))
        await started.wait()
        h.clock.advance(3_600_000)
        assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10, in_progress_older_than_ms=60_000)).reclaimed == 1
        sent_again = _copies(h)[-1]
        await h.handler.on_message_abandoned(_message(first), reason="max delivery attempts reached", attempts=3)
        second = await _request(h, job)
        may_end.set()
        await slow
        await h.deliver(sent_again)
        assert runs == [first.force_id]
        await h.deliver(second)
    assert runs == [first.force_id, second.force_id]


async def test_the_output_a_pause_kept_does_not_answer_a_request_made_since(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    """The paused job's own message is older than the request and may come first: it resumes, and the request still gets its fresh run."""
    h, job = BudgetHarness(fleet), make_job()
    h.seed(job, ProgressStatus.PAUSED, paused_output="kept", paused_fingerprint=h.expected_fingerprint(job))
    resume = AsyncMock(return_value=COMPLETED)
    monkeypatch.setattr(h.stage, "resume_paused", resume, raising=False)
    forced = await _request(h, job)
    await h.deliver(job)
    assert (h.stage.runs, resume.await_count) == (0, 1)
    await h.deliver(forced)
    assert (h.stage.runs, resume.await_count) == (1, 1)


@pytest.mark.parametrize("older", ["ordinary", "answered request", "request not answered yet"])
async def test_no_older_copy_acts_on_a_claim_that_waits_for_its_budget(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch, older: str) -> None:
    """The claim is written before the pause budget is reset. With Redis down the reset fails and the claim is let go, so nothing may be sent for it."""
    h, job = BudgetHarness(fleet), make_job()
    h.seed(job, ProgressStatus.FAILED, reason="before")
    copy = job if older == "ordinary" else await _request(h, job)
    if older == "answered request":
        h.stage.result = StageResult(outcome=StageOutcome.FAILED, reason="before")
        await _deliver(h, copy)
    elif older == "request not answered yet":
        await h.handler.on_message_abandoned(_message(copy), reason="max delivery attempts reached", attempts=3)
    runs = h.stage.runs

    async def redis_is_down(self: PauseStore, *_args: object, **_kwargs: object) -> None:
        raise PauseStoreUnavailable("redis is down")

    async def the_older_copy_comes_first(self: PauseStore, *args: object, **kwargs: object) -> None:
        claim = h.state(job)
        assert claim.status is ProgressStatus.QUEUED and claim.force
        with pytest.raises(StagePaused) if older == "ordinary" else contextlib.nullcontext():
            await h.deliver(copy)
        assert h.state(job) == claim
        await redis_is_down(self)

    monkeypatch.setattr(PauseStore, "get", redis_is_down)
    monkeypatch.setattr(PauseStore, "reset", the_older_copy_comes_first)
    with pytest.raises(StageBudgetResetError):
        await h.coordinator.redrive(job.view, "classify", priority=Priority.BULK, force=True)
    assert h.stage.runs == runs and h.state(job).status is ProgressStatus.FAILED


@pytest.mark.parametrize("answered", [True, False])
async def test_an_older_copy_does_not_complete_a_newer_claim_from_the_output_in_place(answered: bool) -> None:
    """The output is still current, so an ordinary delivery would report the stage complete before the new request has run."""
    h = WorkerHarness()
    job = _current(h)
    earlier = await _request(h, job)
    if answered:
        await h.deliver(earlier)
    else:
        await h.handler.on_message_abandoned(_message(earlier), reason="max delivery attempts reached", attempts=3)
    runs = h.stage.runs
    newer = await _request(h, job)
    claim, written = h.state(job), list(h.headlines.writes)
    await h.deliver(earlier)
    assert h.state(job) == claim and h.headlines.writes == written and h.stage.runs == runs
    await h.deliver(newer)
    assert h.stage.runs == runs + 1 and h.state(job).force_answered[-1] == newer.force_id


async def test_an_older_copy_of_another_record_still_gets_that_record_its_status() -> None:
    """Copies of one content share the state; the job of the newer request writes the status of its own record only."""
    h = WorkerHarness()
    job = _current(h)
    twin = await _request(h, job.model_copy(update={"record_ids": ("rec-twin",)}))
    await h.handler.on_message_abandoned(_message(twin), reason="max delivery attempts reached", attempts=3)
    newer = await _request(h, job)
    await h.deliver(twin)
    assert h.headlines.writes[-1][0] == ("rec-twin",) and h.headlines.writes[-1][2] is ProgressStatus.COMPLETED
    assert h.stage.runs == 0
    await h.deliver(newer)
    assert h.stage.runs == 1 and h.headlines.writes[-1][0] == job.record_ids


@ENDS
async def test_a_run_whose_record_status_could_not_be_written_is_done_again(monkeypatch: pytest.MonkeyPatch, ends: StageOutcome) -> None:
    """The answer is the last write: a copy that finds the stage ended without it repairs the record's status, by a run as ever."""
    h, job = WorkerHarness(), make_job()
    forced = await _request(h, job)
    h.stage.result = StageResult(outcome=ends, reason="how it ended", record_view=job.view)
    with monkeypatch.context() as down:
        down.setattr(h.headlines, "set_headline", AsyncMock(side_effect=ConnectionError("graph unavailable")))
        with pytest.raises(ConnectionError):
            await h.deliver(forced)
    assert h.state(job).force_answered == ()
    await _deliver(h, forced)
    assert h.headlines.writes[-1][2] is ProgressStatus(ends.value.upper()) and h.state(job).force_answered == (forced.force_id,)


async def test_a_failed_run_that_did_not_release_the_waiting_copies_is_done_again() -> None:
    """The release only logs its failure, so nothing else would try it again."""
    h, job = WorkerHarness(), make_job()
    release = AsyncMock(side_effect=[ConnectionError("graph unavailable"), None])
    h.handler._on_headline_settled = release
    forced = await _request(h, job)
    h.stage.result = StageResult(outcome=StageOutcome.FAILED, reason="refused")
    for answered in ((), (forced.force_id,)):
        with pytest.raises(StageFailed):
            await h.deliver(forced)
        assert h.state(job).force_answered == answered
    assert h.stage.runs == release.await_count == 2


async def test_a_run_whose_answer_could_not_be_written_has_still_done_its_work(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    h, job = WorkerHarness(), make_job()
    forced = await _request(h, job)
    write = h.states.cas

    async def all_but_the_answer(key: str, **kwargs: object) -> bool:
        if "force_answered" in getattr(kwargs.get("patch"), "model_fields_set", ()):
            raise ConnectionError("graph unavailable")
        return await write(key, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(h.states, "cas", all_but_the_answer)
    with caplog.at_level(logging.WARNING):
        await h.deliver(forced)
    assert h.state(job).status is ProgressStatus.COMPLETED and h.headlines.writes[-1][2] is ProgressStatus.COMPLETED
    logged_line(caplog.records, logging.WARNING, "stage.force_answer_failed")


async def test_a_forced_job_of_an_older_release_runs_as_it_did() -> None:
    h = WorkerHarness()
    job = _current(h)
    nameless = job.model_copy(update={"force": True})
    for _ in range(2):
        await h.deliver(nameless)
    assert h.stage.runs == 2 and h.state(job).force_answered == ()
