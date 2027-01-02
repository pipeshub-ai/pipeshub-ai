"""Runs one stage job: claim, skip when current, run within budget, record the outcome, dispatch successors.

The stage consumer uses a ``StageJobHandler`` as its message handler and as its
abandonment sink. Each state write is a CAS on the job's own state and on the run that
claimed it (its ``attempt``), and each record-status write is a CAS on the record's content
revision, so neither a duplicate delivery, a run the sweeper reclaimed and handed to another
worker, nor a job for a superseded revision can overwrite newer work. Outcomes map onto what the consumers
already understand: RETRY is a transient error, PAUSED a requeue without an attempt, and
FAILED a terminal error that dead-letters the job.
"""

import asyncio
import logging
import os
import socket
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from typing import Any

from pydantic import ValidationError

from app.ai_mode.errors import AiModeNotUnderstoodError
from app.config.constants.arangodb import ProgressStatus
from app.core.org_context import for_org
from app.exceptions.indexing_exceptions import (
    AISettingsUnavailableError,
    ProcessingError,
)
from app.modules.pipeline.connector_gate import ConnectorBeingDeleted
from app.modules.pipeline.coordinator import Coordinator
from app.modules.pipeline.followers import FOLLOWER_STAGES, FollowerPublisher
from app.modules.pipeline.models import (
    FOREIGN_REASON,
    MODEL_BUDGET,
    ForeignStatus,
    HeadlineField,
    StageFailure,
    StageJob,
    StageOutcome,
    StageResult,
    StageState,
    StageStatePatch,
)
from app.modules.pipeline.pause_budget import (
    PauseState,
    Verdict,
    parked_reason,
    shared_refusal_reason,
)
from app.modules.pipeline.pause_judge import PauseJudge
from app.modules.pipeline.pause_store import BackoffNotElapsed, PauseStoreUnavailable
from app.modules.pipeline.policy import PipelinePolicy
from app.modules.pipeline.registry import StageRegistry
from app.modules.pipeline.stage import (
    Deadline,
    HeadlineStatusWriter,
    Stage,
    StageIO,
    StageStateStore,
)
from app.services.llm_gateway.fleet_hold import RECONCILE_EVERY_TICKS
from app.services.llm_gateway.gateway import JobTrace, llm_job
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    StreamMessage,
    compute_retry_backoff_seconds,
)
from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.error_classifier import is_budget_refusal
from app.services.messaging.precision_flip import precision_flip_in
from app.services.messaging.work_hold import held_delay_s, work_held
from app.services.model_identity.errors import (
    GatewayPolicyError,
    GatewayPolicyKind,
    watch_refusals,
)
from app.services.spend_guard.retry_policy import clamp_retry_after
from app.utils.error_class import log_failure, quotes_content
from app.utils.indexing_timing import note
from app.utils.user_errors import GENERIC_FAILURE, enrichment_failed_reason

# Called once a stage's headline is final on the records it updated, e.g. to release the
# records' QUEUED md5 copies, which wait for the enrichment to end. Raising makes the
# delivery retry; the redelivery finds the state settled and calls it again.
HeadlineSettled = Callable[[StageJob, Sequence[str], ProgressStatus], Awaitable[None]]


# Deliveries that did no work, as the reason on the delivery's index.end (StageOutcome.SKIPPED: the stage did not apply).
_DID_NOTHING = {
    "stale": "stale", "unchanged": "unchanged", "duplicate": "duplicate", "skipped": "not_applicable",
    "foreign": "foreign_state",
}


def _failed_reason_for_users(headline: HeadlineField, reason: str | None = None) -> str:
    """What a record shows when a stage that owns ``headline`` fails.

    The stage's own reason is an internal error (a validation error can quote the model's
    output, and so the document); it stays in the stage state and the log. The record's
    ``reason`` is read by users, so it says what the failure means for the file.
    """
    if headline is HeadlineField.EXTRACTION:
        return enrichment_failed_reason(reason)
    return GENERIC_FAILURE

class StagePaused(RequeueWithoutAttempt):
    """A dependency is paused (its breaker is open): requeue without counting an attempt.

    The run ended cleanly, so it does not count toward the delivery backstop either: a job
    waits out an outage of any length, and its growing delay bounds how often it comes back.
    """

    counts_toward_backstop = False


class StageHeldForDelete(StagePaused):
    """The job's connector is being deleted: hand it back for later, having written nothing.

    Not settled, since a delete can be put back: once it sticks the job finds its records gone
    and is dropped as stale; after a revert it runs. A run held mid-way leaves its claim
    IN_PROGRESS, which the redelivery takes over like a crashed run's.

    Only this message waits: the other connectors' jobs on the stage keep running.
    """

    pauses_consumer = False


class StageWaitsForPrecision(StagePaused):
    """A write of the stage met an index that holds another weight precision than the server serves.

    Handed back to the queue with no delivery attempt counted. The run's claim is settled as QUEUED, so the
    redelivery claims it again. Only this message waits; the read-time check holds back new work.
    """

    pauses_consumer = False


class StageInBackoff(StagePaused):
    """This job's own next send is not due yet (its backoff, or a parked document's re-check).

    Not a problem of the stage's dependency: only this message waits, and it holds no worker slot while it does.
    """

    pauses_consumer = False


# How long a job held for a delete waits before it is delivered again.
HELD_FOR_DELETE_DELAY_S = 60.0


class StageRetry(Exception):
    """A transient failure: requeue with backoff, counting an attempt."""


class StageFailed(ProcessingError):
    """A terminal failure: the consumer dead-letters the job."""


# A delivery that finds its state settled here is a leftover duplicate.
_SETTLED = frozenset({ProgressStatus.SKIPPED, ProgressStatus.FAILED})
_TERMINAL = frozenset({ProgressStatus.COMPLETED, ProgressStatus.SKIPPED, ProgressStatus.FAILED})
#: A claim is waiting for its job, or its run is under way.
_CLAIMED = frozenset({ProgressStatus.QUEUED, ProgressStatus.IN_PROGRESS})
#: Answered forced requests a state remembers. Their copies come within a day, and a file is rarely forced this often in one.
_FORCE_ANSWERS_KEPT = 8
SUPERSEDED = "superseded by a newer revision"
# Drops the output a pause kept on the state (``StageState.paused_output``).
_NOTHING_PAUSED: dict[str, str | None] = {"paused_output": None, "paused_fingerprint": None}
# How deliveries ended, per stage, for /health. The keys are fixed at construction, so a
# snapshot taken from another thread never sees a dict change size.
OUTCOME_COUNTERS: tuple[str, ...] = (
    "completed", "unchanged", "skipped", "stale", "retry", "paused", "failed", "duplicate", "error", "abandoned",
    # The job's state is in a status a newer release wrote: that release owns it, so nothing ran.
    "foreign",
)


def _now_ms() -> int:
    return int(time.time() * 1000)


def _default_worker_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


MODEL_ACCESS_REFUSED = (
    "The model gateway does not let PipesHub's background key use this model, so retrying cannot help. "
    "Allow the model for that key in the gateway, or clear the key in the connection's identity forwarding "
    "settings, then re-index."
)


def _fail_refused_model_access(result: StageResult, refusals: Sequence[GatewayPolicyError]) -> StageResult:
    """A model-access refusal comes back the same on every attempt until an admin changes the key's access."""
    if result.outcome is not StageOutcome.RETRY or not any(r.kind is GatewayPolicyKind.MODEL_ACCESS for r in refusals):
        return result
    return StageResult(
        outcome=StageOutcome.FAILED,
        reason=f"{MODEL_ACCESS_REFUSED} ({result.reason})" if result.reason else MODEL_ACCESS_REFUSED,
        failure=StageFailure.MODEL_ACCESS_REFUSED,
    )


def _budget_failure(verdict: Verdict) -> StageFailure:
    """Which limit of the pause budget a failing verdict stands for."""
    return StageFailure.WAIT_LIMIT if verdict is Verdict.FAIL_WALL else StageFailure.SENDS_SPENT


class StageJobHandler:
    def __init__(
        self,
        registry: StageRegistry,
        states: StageStateStore,
        headlines: HeadlineStatusWriter,
        coordinator: Coordinator,
        io_for: Callable[[StageJob, Deadline], StageIO],
        *,
        logger: logging.Logger,
        worker_id: str | None = None,
        clock_ms: Callable[[], int] = _now_ms,
        on_headline_settled: HeadlineSettled | None = None,
        pause_judge: PauseJudge | None = None,
        stage_enabled: Callable[[str, str], bool] | None = None,
        policy_for: Callable[[str], Awaitable[PipelinePolicy]] | None = None,
        followers: FollowerPublisher | None = None,
    ) -> None:
        super().__init__()
        self._stage_enabled = stage_enabled or (lambda _stage, _org: True)
        # The org's policy now (its AI mode), read before each run: a job queued before the org went Private must not
        # reach the model. None runs every stage, as before.
        self._policy_for = policy_for
        # Publishes the follower job when a classify or entities state becomes terminal (None: no hook).
        self._followers = followers
        # The pause budget (``pause_budget``). None runs without one: a paused job then waits without bound.
        self._pause = pause_judge
        self._redrive_passes = 0
        self._registry = registry
        self._states = states
        self._headlines = headlines
        self._coordinator = coordinator
        self._io_for = io_for
        self._logger = logger
        self._worker_id = worker_id or _default_worker_id()
        self._clock_ms = clock_ms
        self._on_headline_settled = on_headline_settled
        self._outcomes = {name: dict.fromkeys(OUTCOME_COUNTERS, 0) for name in registry.names()}

    async def __call__(self, message: StreamMessage) -> AsyncGenerator[PipelineEvent, None]:
        job, stage = self._parse(message)
        # The delivery's index.end is the job's one line; the stage's steps time themselves on it.
        note(stage=job.stage, job=job.job_id, record_id=job.record_ids[0])
        try:
            await self._handle(job, stage)
        except (StagePaused, StageRetry):
            raise
        except Exception as exc:
            # A flip of the weight precision may sit under any wrapper the stage put around it.
            flip = precision_flip_in(exc)
            if flip is None:
                raise
            raise StageWaitsForPrecision(str(flip), delay_s=flip.delay_s) from exc
        # The consumer releases the job's permit on INDEXING_COMPLETE; nothing held a parse slot.
        data = PipelineEventData(record_id=job.job_id)
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=data)
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=data)

    async def on_message_abandoned(self, message: StreamMessage | None, *, reason: str, attempts: int) -> None:
        """``AbandonedMessageSink``: a dead-lettered job leaves its stage FAILED, never stranded. Never raises."""
        if message is None:
            self._logger.error("Discarded an unparseable stage message (%s)", reason)
            return
        try:
            job = StageJob.model_validate(message.payload)
        except ValidationError:
            self._logger.error("Discarded a stage message that is not a job (%s)", reason)
            return
        self._count(job.stage, "abandoned")
        try:
            state = await self._states.get(job.state_key)
            if state is None or isinstance(state.status, ForeignStatus) or state.status in _TERMINAL:
                return
            why = f"Stage job discarded after {attempts} attempt(s): {reason}"
            failed = await self._states.cas(
                job.state_key,
                expected=state.status,
                new=ProgressStatus.FAILED,
                patch=StageStatePatch(
                    reason=why, finished_at_ms=self._clock_ms(), worker_id=None, **self._terminal_marks(job.stage)
                ),
                # A newer run claimed since is not this message's to fail.
                expected_attempt=state.attempt,
            )
            if failed:
                await self._publish_followers(job, state.attempt)
            if failed and self._registry.has(job.stage):
                headline = self._registry.get(job.stage).headline
                if headline is not None:
                    updated = await self._headlines.set_headline(
                        job.record_ids, headline, ProgressStatus.FAILED, rev=job.rev,
                        reason=_failed_reason_for_users(headline),
                    )
                    await self._headline_settled(job, updated, ProgressStatus.FAILED)
        except Exception as e:
            log_failure(self._logger, "stage.abandon_failed", e, level=logging.WARNING, include_error_text=not quotes_content(e))

    def outcomes(self, stage: str) -> dict[str, int]:
        """How this process's deliveries of ``stage`` ended since it started."""
        return dict(self._outcomes.get(stage, {}))

    def _count(self, stage: str, outcome: str) -> None:
        counters = self._outcomes.get(stage)
        if counters is not None:
            counters[outcome] += 1
        # The delivery's index.end says it too. A run that worked says stage_outcome once its result is recorded (_apply).
        if outcome in _DID_NOTHING:
            note(outcome="skipped", reason=_DID_NOTHING[outcome])

    def _parse(self, message: StreamMessage) -> tuple[StageJob, Stage[Any]]:
        try:
            job = StageJob.model_validate(message.payload)
        except ValidationError as exc:
            note(stage_failure=StageFailure.INVALID_JOB.value)
            raise StageFailed(f"invalid stage job: {exc}") from exc
        if not self._registry.has(job.stage):
            note(stage_failure=StageFailure.UNKNOWN_STAGE.value)
            raise StageFailed(f"no stage named {job.stage!r} runs here", record_id=job.job_id)
        return job, self._registry.get(job.stage)

    async def _handle(self, job: StageJob, stage: Stage[Any]) -> None:
        try:
            await self._handle_job(job, stage)
        except ConnectorBeingDeleted:
            # Nothing more is written: the delete removes the records and their stage states,
            # and a write here would make its batch lose a write conflict.
            self._logger.debug(
                "Stage job %s belongs to connector %s, which is being deleted; holding it for %.0fs",
                job.job_id,
                job.connector_id,
                HELD_FOR_DELETE_DELAY_S,
            )
            self._count(job.stage, "paused")
            note(stage_outcome="paused")
            raise StageHeldForDelete(
                f"connector {job.connector_id} is being deleted", delay_s=HELD_FOR_DELETE_DELAY_S
            ) from None

    async def _handle_job(self, job: StageJob, stage: Stage[Any]) -> None:
        if not self._stage_enabled(job.stage, job.org_id):
            # Turned off for this org after the job was queued: nothing is read or written for it.
            self._count(job.stage, "skipped")
            return
        io = self._io_for(job, Deadline(stage.budget_s))
        connector_deleting = getattr(io, "connector_deleting", None)
        if connector_deleting is not None and await connector_deleting(job):
            # Before the state is claimed, so a held job has written nothing at all.
            raise ConnectorBeingDeleted(job.connector_id)
        if await work_held(job.org_id, job.connector_id, models=True):
            self._count(job.stage, "paused")
            note(stage_outcome="paused")
            # Off the queue, as an unpublished claim: the sweep passes over what is on hold and publishes it afterwards.
            # Not before its publisher noted the publication: that note, coming later, would hide the claim from the sweep.
            claim = None if job.record_events else await self._states.get(job.state_key)
            if claim is not None and claim.published_at_ms is not None and await self._states.cas(
                job.state_key, expected=ProgressStatus.QUEUED, new=ProgressStatus.QUEUED, patch=StageStatePatch(published_at_ms=None),
            ):
                return
            raise StageInBackoff(
                f"stage job {job.job_id}: its organisation or connector is on hold", delay_s=held_delay_s(), log_level=logging.DEBUG
            )
        state = await self._state_for(job, io)
        if state is None:
            self._logger.debug(
                "Stage job %s has no state and none of its records is left on its revision; dropping it",
                job.job_id,
            )
            self._count(job.stage, "stale")
            return
        if isinstance(state.status, ForeignStatus):
            # Handing it back would pause this stage's consumer, and after a rollback no pod would ever take it.
            self._logger.debug(
                "Stage job %s: its state is %s, %s; leaving it", job.job_id, state.status.value, FOREIGN_REASON
            )
            self._count(job.stage, "foreign")
            note(foreign_status=state.status.value)
            return
        status = state.status
        if job.force and job.force_id is not None:
            # The sweep publishes a job that waits again, and a broker may deliver one twice, so copies of a forced request
            # come late: once a run has answered it, or a newer request has claimed the stage, whose own job makes the fresh
            # run (and only once its pause budget is reset). Such a copy leaves that claim alone. Otherwise it is an ordinary
            # delivery, or each of them would call the model again.
            overtaken = status in _CLAIMED and state.force_id not in (None, job.force_id)
            if overtaken and set(job.record_ids) <= set(state.record_ids):
                self._logger.debug("Stage job %s: a newer forced request holds the claim; ignoring this delivery", job.job_id)
                self._count(job.stage, "duplicate")
                return
            if overtaken or job.force_id in state.force_answered:  # overtaken: its own records still need their status
                job = job.model_copy(update={"force": False})
        fingerprint = (await stage.fingerprint(job, io)).digest()

        # A fingerprint is stored only by a run that completed, and cleared when a run
        # starts, so an equal one means this revision's output is already current.
        if not job.force and state.fingerprint == fingerprint and await self._output_in_place(job, stage, io, state):
            await self._complete_unchanged(job, stage, state, status, fingerprint)
            self._count(job.stage, "unchanged")
            return
        if status in _SETTLED and not job.force:
            self._logger.debug("Stage job %s is already %s; ignoring this delivery", job.job_id, status.value)
            self._count(job.stage, "duplicate")
            return
        prior, refusal = await self._budget_before_run(job, state)
        run_attempt = state.attempt + 1
        claimed = await self._states.cas(
            job.state_key,
            expected=status,
            new=ProgressStatus.IN_PROGRESS,
            patch=StageStatePatch(
                worker_id=self._worker_id,
                attempt=run_attempt,
                started_at_ms=self._clock_ms(),
                finished_at_ms=None,
                fingerprint=None,
                reason=None,
                # A forced run starts over: what an earlier pause kept must not outlive it.
                **(_NOTHING_PAUSED if job.force else {}),
            ),
            expected_attempt=state.attempt,
        )
        if not claimed:
            raise StageRetry(f"stage job {job.job_id} changed state while it was being claimed")
        note(stage_attempt=run_attempt)
        allowance = None if refusal is not None else await self._reserve_sends(job, stage, run_attempt)

        trace: JobTrace | None = None
        budget: asyncio.Timeout | None = None
        refusals: list[GatewayPolicyError] = []
        try:
            if refusal is not None:
                # The budget of this revision is spent: an automatic re-dispatch must not send anything. A stage the
                # org's AI mode turns off is skipped for that, as an unspent one is, not failed for its budget.
                mode_refusal = await self._refused_by_ai_mode(job)
                last = f" Last status: {state.reason}" if state.reason else ""
                # A record that never ran here is refused for the content's sake (the budget is shared by identical content).
                never_ran = state.attempt == 0
                result = mode_refusal or StageResult(
                    outcome=StageOutcome.FAILED, reason=shared_refusal_reason() if never_ran else f"{refusal[1]}{last}",
                    failure=StageFailure.IDENTICAL_CONTENT_FAILED if never_ran else _budget_failure(refusal[0]),
                )
            else:
                with llm_job(job.state_key, allowance=allowance) as trace, watch_refusals() as refusals:
                    async with asyncio.timeout(stage.budget_s) as budget:
                        result = await self._run_or_resume(job, stage, io, state, prior, fingerprint)
                    result = _fail_refused_model_access(result, refusals)
        except TimeoutError:
            if budget is not None and budget.expired():  # not a shorter timeout raised inside the stage
                note(timeout_s=stage.budget_s)
            if trace is not None and budget is not None and budget.expired():
                # The stage's own deadline cut off a request that never answered: a hang is a failed send.
                trace.meter.failed += trace.abandoned
                trace.abandoned = 0
            # A refusal met before the deadline (the gateway records it before settling with the fleet) still fails the stage.
            result = _fail_refused_model_access(
                StageResult(outcome=StageOutcome.RETRY, reason=f"ran past its {stage.budget_s:.0f}s budget"), refusals
            )
        except ConnectorBeingDeleted:
            await self._commit_sends(job, run_attempt, trace)
            raise
        except Exception as exc:
            if is_budget_refusal(exc):
                # The gateway refused a model call of the stage for budget (the call itself, or a write that embeds): not a
                # failure of this job. It waits for the budget like for any dependency that is down: backed off, no attempt
                # spent, and ended by the pause wall with a reason that names the budget.
                result = StageResult.paused_for_budget()
            elif (
                refused := _fail_refused_model_access(StageResult(outcome=StageOutcome.RETRY, reason=type(exc).__name__), refusals)
            ).outcome is StageOutcome.FAILED:
                # A refusal raised out of the stage (a write that embeds re-raises it) would be queued and sent again, refused the same.
                result = refused
            else:
                await self._commit_sends(job, run_attempt, trace)
                # The consumer classifies it (retry or dead-letter); the reason stays for whoever looks next.
                self._count(job.stage, "error")
                if not await self._settle(
                    job, ProgressStatus.QUEUED, attempt=run_attempt, reason=f"{type(exc).__name__}: {exc}"
                ):
                    # Another run owns the job now; this line is the failure's only trace.
                    log_failure(
                        self._logger, "stage.run_failed", exc, level=logging.WARNING, reason="superseded",
                        include_error_text=not quotes_content(exc),
                    )
                    return
                raise
        if result.outcome is not StageOutcome.PAUSED or result.waited_for:
            # A PAUSED outcome for the model is committed by its verdict, from the counts it carries; every other one
            # commits what the run spent here. A pause for something else (``waited_for``) carries no counts, so the
            # failed sends its model calls made before it (a request that failed, then one that answered) count here.
            committed = await self._commit_sends(
                job, run_attempt, trace, finished=result.outcome in (StageOutcome.COMPLETED, StageOutcome.SKIPPED)
            )
            if result.outcome is StageOutcome.RETRY and committed is not None and trace is not None and trace.requests > 0:
                # Failed sends in a run that retries: the next send waits the backoff too.
                await self._pause.back_off(
                    job, committed, retry_after_s=result.retry_after_s, latency_s=trace.failed_latency_s
                )
        await self._apply(
            job, stage, result, fingerprint, attempt=run_attempt, was_paused=state.status is ProgressStatus.PAUSED
        )

    async def _run_or_resume(
        self, job: StageJob, stage: Stage[Any], io: StageIO, state: StageState, prior: PauseState | None, fingerprint: str
    ) -> StageResult:
        """The stage's run, or its ``resume_paused`` from the output its last pause kept for this fingerprint: on the
        stage state when the pause budget could not be written then, else with the budget. A forced run starts over; a
        stage that cannot use the kept output (it returns None) runs from the start."""
        refused = await self._refused_by_ai_mode(job)
        if refused is not None:
            return refused
        kept = None
        if not job.force:
            kept = state.paused_output_for(fingerprint) or (prior.kept_for(fingerprint) if prior is not None else None)
        resume = getattr(stage, "resume_paused", None)
        if kept is not None and resume is not None:
            result = await resume(job, io, kept)
            if result is not None:
                note(stage_resumed=True)
                return result
        return await stage.run(job, io)

    async def _refused_by_ai_mode(self, job: StageJob) -> StageResult | None:
        """The run's result when the org's AI mode stops it before any model call; None lets it run."""
        if self._policy_for is None:
            return None
        try:
            policy = await self._policy_for(job.org_id)
        except AISettingsUnavailableError as exc:
            # Nothing was sent: the job waits for the settings like for any dependency, without spending an attempt.
            return StageResult(outcome=StageOutcome.PAUSED, reason=str(exc), sent=False, waited_for="AI settings")
        except AiModeNotUnderstoodError as exc:
            return StageResult(outcome=StageOutcome.FAILED, reason=str(exc), failure=StageFailure.AI_MODE_NOT_UNDERSTOOD)
        if policy.off_by_ai_mode(job.stage):
            note(ai_mode_skipped=job.stage)
            return StageResult(outcome=StageOutcome.SKIPPED, reason=policy.skip_reason(job.stage), record_view=job.view)
        return None

    async def _budget_before_run(
        self, job: StageJob, state: StageState
    ) -> tuple[PauseState | None, tuple[Verdict, str] | None]:
        """The job's pause budget so far, and the refusal when it is spent; judged before the job is claimed.

        A budget that cannot be read defers the job (``StagePaused``, nothing written), whatever its status: an
        automatic redrive leaves a FAILED job QUEUED with its spent budget, so "not readable" is never "not spent". A
        forced run starts over (the coordinator reset its budget) and goes ahead; its calls pause while Redis is down."""
        if self._pause is None or not self._pause.available:
            return None, None
        try:
            prior = await self._pause.prior(job)
            # A forced run too: its claim reset the budget (due time 0), so only an early redelivery of it waits.
            wait = await self._pause.wait_before_run(job, prior)
            if wait is not None:
                # The backoff has not elapsed (a redelivery, a restart or a re-dispatch came early): nothing is claimed or sent.
                self._count(job.stage, "paused")
                raise StageInBackoff(f"stage job {job.job_id} waits for its backoff", delay_s=wait, log_level=logging.DEBUG)
            refusal = None if job.force else await self._pause.spent(job, prior)
            if refusal is not None:
                # The attempt it would claim: a reset that fenced the state's older runs must not fence this refusal.
                await self._pause.finalize(job, attempt=state.attempt + 1, gen=prior.gen if prior is not None else None)
        except PauseStoreUnavailable as exc:
            if job.force:
                return None, None
            self._count(job.stage, "paused")
            raise StagePaused(
                f"the pause budget cannot be read ({exc}); holding stage job {job.job_id}",
                delay_s=compute_retry_backoff_seconds(max(state.attempt, 1)),
            ) from None
        return prior, refusal

    async def _state_for(self, job: StageJob, io: StageIO) -> StageState | None:
        """The job's state, recreated when its claim is missing; None when its records are gone.

        A delete removes the stage states with the records, so a job delivered after it would
        otherwise put back a state that nothing refers to and no later delete removes.
        """
        state = await self._states.get(job.state_key)
        if state is None:
            current_record_ids = getattr(io, "current_record_ids", None)
            if current_record_ids is not None and not await current_record_ids(job):
                return None
            # The claim is missing (a hand-published job, or a state that was cleaned up).
            _ = await self._states.create_if_absent(StageState.from_job(job, ProgressStatus.QUEUED, self._clock_ms()))
            state = await self._states.get(job.state_key)
        if state is None:
            raise StageRetry(f"no state could be created for stage job {job.job_id}")
        return state

    async def _output_in_place(self, job: StageJob, stage: Stage[Any], io: StageIO, state: StageState) -> bool:
        """Whether an unchanged job's output is still where readers find it, restoring a kept one.

        Classification lives in the stored record, which a re-index of unchanged content rewrites
        without it; the output kept with the state goes back without running the stage.
        """
        lost = getattr(stage, "output_lost", None)
        if lost is not None and await lost(job, io, state.output):
            return False
        present = getattr(stage, "output_present", None)
        if present is None or await present(job, io):
            return True
        restore = getattr(stage, "restore_output", None)
        if state.output is None or restore is None:
            return False
        # A forced run claims the state before it saves, and saves under the same record lease, so
        # a restore that re-checks the state under that lease can never land after the run's output.
        return bool(await restore(job, io, state.output, still_current=lambda: self._state_unchanged(job, state)))

    async def _state_unchanged(self, job: StageJob, seen: StageState) -> bool:
        now = await self._states.get(job.state_key)
        return now is not None and (now.status, now.attempt, now.fingerprint, now.output) == (
            seen.status, seen.attempt, seen.fingerprint, seen.output
        )

    async def _complete_unchanged(
        self, job: StageJob, stage: Stage[Any], state: StageState, status: ProgressStatus, fingerprint: str
    ) -> None:
        # Also when it read COMPLETED: a run claimed since must not be reported complete on its behalf.
        # The attempt it read fences that: a forced redrive that claimed (and maybe finished) in the
        # meantime has moved it on, even when the status has come back round to COMPLETED.
        already = status is ProgressStatus.COMPLETED
        if not await self._states.cas(
            job.state_key,
            expected=status,
            new=ProgressStatus.COMPLETED,
            patch=StageStatePatch(**self._terminal_marks(job.stage))
            if already
            else StageStatePatch(finished_at_ms=self._clock_ms(), reason=None, **self._terminal_marks(job.stage)),
            expected_attempt=state.attempt,
        ):
            raise StageRetry(f"stage job {job.job_id} changed state while completing")
        await self._publish_followers(job, state.attempt)
        result = StageResult(
            outcome=StageOutcome.COMPLETED, fingerprint=fingerprint, reason="inputs unchanged", record_view=job.view
        )
        await self._clear_pause(job, state.attempt)
        await self._finish(job, stage, result)

    async def _apply(
        self, job: StageJob, stage: Stage[Any], result: StageResult, fingerprint: str, *, attempt: int,
        was_paused: bool = False,
    ) -> None:
        outcome = result.outcome
        self._count(job.stage, outcome.value)
        # A run that no longer owns its state (the sweeper reclaimed it and another worker
        # claimed it) reports nothing further: the owner settles, writes headlines and dispatches.
        if outcome is StageOutcome.COMPLETED:
            if not await self._settle(
                job, ProgressStatus.COMPLETED, attempt=attempt, fingerprint=fingerprint, output=result.output
            ):
                return
            note(stage_outcome=outcome.value)
            await self._clear_pause(job, attempt)
            await self._finish(
                job, stage, result.model_copy(update={"fingerprint": fingerprint, "record_view": result.record_view or job.view})
            )
            await self._answer_forced_request(job, ProgressStatus.COMPLETED, attempt)
        elif outcome is StageOutcome.SKIPPED:
            if not await self._settle(job, ProgressStatus.SKIPPED, attempt=attempt, reason=result.reason):
                return
            await self._clear_pause(job, attempt)
            await self._finish(job, stage, result.model_copy(update={"record_view": result.record_view or job.view}))
            await self._answer_forced_request(job, ProgressStatus.SKIPPED, attempt)
        elif outcome is StageOutcome.STALE:
            # Terminal for this revision so the sweeper never revives it; nothing else is written.
            _ = await self._settle(
                job, ProgressStatus.SKIPPED, attempt=attempt, reason=result.reason or SUPERSEDED, superseded=True
            )
        elif outcome is StageOutcome.RETRY:
            if not await self._settle(job, ProgressStatus.QUEUED, attempt=attempt, reason=result.reason):
                return
            note(stage_outcome=outcome.value)
            raise StageRetry(result.reason or f"stage {job.stage} asked to retry")
        elif outcome is StageOutcome.PAUSED:
            judgement = (
                await self._pause.judge(job, result, attempt=attempt, fingerprint=fingerprint)
                if self._pause is not None
                else None
            )
            if judgement is not None and judgement.decision.verdict.is_fail:
                # The budget is spent: a poison document, a lone job at the send cap, or the wall.
                reason = judgement.decision.reason or f"stage {job.stage} failed"
                await self._pause.finalize(job, judgement.scope, attempt=attempt, gen=judgement.decision.state.gen)
                await self._fail(job, stage, reason, attempt=attempt, failure=_budget_failure(judgement.decision.verdict))
                return
            verdict = judgement.decision.verdict if judgement is not None else None
            reason = result.reason
            if verdict is Verdict.PARK or verdict is Verdict.REDRIVE:
                reason = parked_reason(judgement.decision.state, await self._pause.limits(), result.provider_label)
            paused = _NOTHING_PAUSED
            if judgement is None:
                # The budget, which keeps a paused output, could not be written: the state keeps it instead. A pause with
                # none leaves what is there, as the budget's own note is left.
                paused = {"paused_output": result.output, "paused_fingerprint": fingerprint} if result.output else {}
            if not await self._settle(job, ProgressStatus.PAUSED, attempt=attempt, reason=reason, paused=paused):
                return
            note(stage_outcome=outcome.value)
            if judgement is not None:
                await self._redrive_capped(judgement.scope, judgement.redrive, judgement.episode)
            if judgement is not None and judgement.delay_s is not None:
                # A send was made (or the job is parked): its next one waits for the backoff, with no worker slot held. The
                # due time is also stored, so a redelivery before it waits too (``_budget_before_run``).
                delay = max(clamp_retry_after(result.retry_after_s) or 0.0, judgement.delay_s)
                raise StageInBackoff(
                    reason or f"stage {job.stage} is paused", delay_s=delay,
                    log_level=logging.DEBUG if was_paused else logging.WARNING,
                )
            # Nothing was sent (a refusal): backs off like a retry (15 s, 1 min, 4 min, then every 5 min) so a long
            # outage costs little, and never returns before the dependency said it might be back.
            delay = max(clamp_retry_after(result.retry_after_s) or 0.0, compute_retry_backoff_seconds(attempt))
            if verdict is Verdict.REDRIVE:
                delay += judgement.jitter_s
            elif self._pause is not None:
                delay += await self._pause.hold_jitter(result)
            # One WARNING per episode: a job that was already PAUSED and pauses again repeats what its first pause said.
            # A refusal for budget waits per message: the gateway may scope budgets by org or group, so one refused job says
            # nothing of the others, and stopping the pod's claiming would hold back jobs the budget does not refuse.
            raise (StageInBackoff if result.waited_for == MODEL_BUDGET else StagePaused)(
                reason or f"stage {job.stage} is paused",
                delay_s=delay,
                log_level=logging.DEBUG if was_paused else logging.WARNING,
            )
        else:
            reason = result.reason or f"stage {job.stage} failed"
            await self._fail(job, stage, reason, attempt=attempt, failure=result.failure or StageFailure.UNSPECIFIED)

    async def _fail(self, job: StageJob, stage: Stage[Any], reason: str, *, attempt: int, failure: StageFailure) -> None:
        # A failure always says why: an empty or blank reason (an exception with no message) would leave a record FAILED
        # with nothing to read.
        reason = reason.strip() or f"stage {job.stage} failed (no further detail was reported)"
        if not await self._settle(job, ProgressStatus.FAILED, attempt=attempt, reason=reason):
            return
        # The reason can quote the document, so the end line leaves it out: the code is what says why there.
        note(stage_outcome="failed", stage_failure=failure.value)
        followed_up = True
        if stage.headline is not None:
            updated = await self._headlines.set_headline(
                job.record_ids, stage.headline, ProgressStatus.FAILED, rev=job.rev,
                reason=_failed_reason_for_users(stage.headline, reason),
            )
            try:
                await self._headline_settled(job, updated, ProgressStatus.FAILED)
            except Exception as e:
                followed_up = False
                log_failure(
                    self._logger, "stage.follow_up_failed", e, level=logging.WARNING,
                    include_error_text=not quotes_content(e),
                )
        if followed_up:
            await self._answer_forced_request(job, ProgressStatus.FAILED, attempt)
        raise StageFailed(reason, record_id=job.job_id)

    async def _answer_forced_request(self, job: StageJob, status: ProgressStatus, attempt: int) -> None:
        """Note on the state that a run has answered the forced request ``job`` belongs to (``_handle_job`` reads it).

        The run's last write: one that stops before its record status, its follow-up and its successors are written is done
        again by the next copy, as ever. Best effort, for the same reason: where it is not written, the copies left run as
        they always did."""
        if not job.force or job.force_id is None:
            return
        try:
            state = await self._states.get(job.state_key)
            if state is None or job.force_id in state.force_answered:
                return
            answered = (*state.force_answered, job.force_id)[-_FORCE_ANSWERS_KEPT:]
            _ = await self._states.cas(
                job.state_key, expected=status, new=status, patch=StageStatePatch(force_answered=answered), expected_attempt=attempt,
            )
        except Exception as e:
            log_failure(self._logger, "stage.force_answer_failed", e, level=logging.WARNING, include_error_text=not quotes_content(e))

    async def _reserve_sends(self, job: StageJob, stage: Stage[Any], attempt: int) -> int | None:
        """Reserve the failed sends this run may make (what the send cap leaves after the committed sends and any
        twin run's reservation); None without a pause budget. When the store cannot be written the job is handed back
        (QUEUED, ``StagePaused``) before it sends anything; a forced run goes ahead unreserved, its calls pause on their
        own while Redis is down."""
        if self._pause is None or not self._pause.available:
            return None
        try:
            return await self._pause.reserve(job, attempt=attempt, stale_ms=int(2 * stage.budget_s * 1000))
        except BackoffNotElapsed as early:
            # Another record of the same content stored a later due time since this run read the budget: hand the job back
            # without a send, the claim settled QUEUED.
            await self._settle(job, ProgressStatus.QUEUED, attempt=attempt, reason="waiting for its backoff")
            self._count(job.stage, "paused")
            raise StageInBackoff(
                f"stage job {job.job_id} waits for its backoff", delay_s=early.wait_s, log_level=logging.DEBUG
            ) from None
        except PauseStoreUnavailable as exc:
            if job.force:
                return None
            await self._settle(job, ProgressStatus.QUEUED, attempt=attempt, reason="the pause budget cannot be read")
            self._count(job.stage, "paused")
            raise StagePaused(
                f"the pause budget cannot be written ({exc}); holding stage job {job.job_id}",
                delay_s=compute_retry_backoff_seconds(max(attempt, 1)),
            ) from None

    async def _commit_sends(
        self, job: StageJob, attempt: int, trace: JobTrace | None, *, finished: bool = False
    ) -> PauseState | None:
        """Commit what a run that did not pause spent (a RETRY, a failure, a timeout, a completion) and release its
        reservation, so the next run's allowance counts it. A commit that fails leaves the reservation to go stale,
        and a stale reservation counts as fully spent."""
        if self._pause is None or not self._pause.available:
            return None
        return await self._pause.commit(job, attempt=attempt, trace=trace, finished=finished)

    async def _clear_pause(self, job: StageJob, attempt: int) -> None:
        """A COMPLETED or SKIPPED revision starts its pause budget over, unless a later attempt has written it since."""
        if self._pause is not None:
            await self._pause.release(job, attempt=attempt)

    async def _redrive_capped(self, scope: str, state_keys: Sequence[str], episode: str = "") -> None:
        """Jobs the charged cap failed in the window of a key hold: the key was the problem, not the document. Each is
        owed a redrive until it is done (``_redrive_one``); what this pass cannot do, the recovery leader retries."""
        if self._pause is None:
            return
        for key in state_keys:
            if await self._redrive_one(key, episode):
                try:
                    await self._pause.redrive_done(scope, key)
                except PauseStoreUnavailable:
                    self._logger.debug("could not mark the hold redrive of %s done; the next pass finds it done", key)

    async def retry_hold_redrives(self) -> int:
        """The recovery leader's pass over the redrives provider holds still owe. Returns how many were completed."""
        if self._pause is None or not self._pause.available:
            return 0
        if self._redrive_passes % RECONCILE_EVERY_TICKS == 0:
            # The scope index is a fast path; the owed sets themselves are the record (``PauseStore.reconcile_owed``).
            try:
                await self._pause.reconcile_owed()
            except PauseStoreUnavailable:
                self._logger.warning("could not reconcile the owed redrive index; using the index as it is", exc_info=True)
        self._redrive_passes += 1
        done = 0
        for scope, owed in (await self._pause.pending_redrives()).items():
            for key, episode in owed:
                if await self._redrive_one(key, episode):
                    await self._pause.redrive_done(scope, key)
                    done += 1
        return done

    async def _redrive_one(self, key: str, episode: str = "") -> bool:
        """Redrive one job a hold owes: a fresh charge count first, then a redrive that is not forced, so its pause budget
        (sends, wall) carries on. True when nothing more is owed: done, or the job no longer needs it. A job still running
        may yet settle FAILED by its charged cap, and a reset or redrive that fails is tried again, so those stay owed."""
        if self._pause is None:
            return True
        try:
            other = await self._states.get(key)
            if other is None or not other.org_id:
                return True
            if other.status is ProgressStatus.IN_PROGRESS:
                return False
            if other.status in (ProgressStatus.QUEUED, ProgressStatus.PAUSED):
                # It will run again: it must not meet its old charge count at the pre-run check. Once per episode,
                # so a pass repeated after its redrive went out leaves the charges a new run has made.
                await self._pause.new_epoch(other.to_job(), episode)
                return True
            if other.status is not ProgressStatus.FAILED:
                return True
            if not self._stage_enabled(other.stage, other.org_id):
                # The sweep never selects FAILED, so the owed entry is the only way back once the stage is on again.
                return False
            # Still owed means the redrive has not gone out (a refused publish, or a crash after the reset), so it is
            # sent even when this episode's reset was already done. A run that has since reached its cap on its own is
            # refused by the pre-run check before it sends, so a redrive here never buys it more sends.
            await self._pause.new_epoch(other.to_job(), episode)
            with for_org(other.org_id, job="stage_hold_redrive"):
                sent = await self._coordinator.redrive(
                    other.to_job().view, other.stage, priority=other.priority, force=False
                )
            if sent is None:
                # Nothing went out (the stage was turned off meanwhile, or another run claimed it): owed while FAILED.
                now = await self._states.get(key)
                return now is None or now.status is not ProgressStatus.FAILED
            return True
        except Exception:
            self._logger.warning("could not redrive stage job %s after a provider hold; it is retried", key, exc_info=True)
            return False

    async def _finish(self, job: StageJob, stage: Stage[Any], result: StageResult) -> None:
        if stage.headline is not None:
            status = ProgressStatus.COMPLETED if result.outcome is StageOutcome.COMPLETED else ProgressStatus.SKIPPED
            updated = await self._headlines.set_headline(
                job.record_ids,
                stage.headline,
                status,
                rev=job.rev,
                reason=result.reason if status is ProgressStatus.SKIPPED else None,
                clear_reason=status is ProgressStatus.COMPLETED,
            )
            if not updated:
                self._logger.debug(
                    "Stage job %s finished, but no bound record is still on revision %s; not dispatching successors",
                    job.job_id,
                    job.rev,
                )
                return
            await self._headline_settled(job, updated, status)
        _ = await self._coordinator.on_stage_done(job, result)

    @staticmethod
    def _terminal_marks(stage: str) -> dict[str, Any]:
        """What the terminal CAS also writes for a stage whose copies follow it: the follower obligation,
        durable on the state row in the same statement, with its progress reset for the new outcome."""
        if stage not in FOLLOWER_STAGES:
            return {}
        return {"followers_due": True, "followers_after_key": None, "published_at_ms": None}

    async def _publish_followers(self, job: StageJob, attempt: int) -> None:
        """Publish the one follower job of this terminal outcome. Never raises: ``followers_due`` stands on the
        row, and the coordinator sweep republishes it."""
        if self._followers is None or job.stage not in FOLLOWER_STAGES:
            return
        await self._followers.publish_terminal(job.org_id, job.virtual_record_id, job.rev, job.stage, attempt)

    async def _headline_settled(self, job: StageJob, record_ids: Sequence[str], status: ProgressStatus) -> None:
        if self._on_headline_settled is not None and record_ids:
            await self._on_headline_settled(job, record_ids, status)

    async def _settle(
        self,
        job: StageJob,
        status: ProgressStatus,
        *,
        attempt: int,
        fingerprint: str | None = None,
        reason: str | None = None,
        output: str | None = None,
        superseded: bool = False,
        paused: Mapping[str, str | None] | None = None,
    ) -> bool:
        """Move this run's state (claimed as ``attempt``) out of IN_PROGRESS; whether it still owned it.

        If the sweeper reclaimed it meanwhile (it took this worker for dead) and nobody claimed it
        since, settle from wherever it is unless that is terminal. Once another run has claimed it,
        the state is that run's: this one writes nothing.

        ``paused`` is what a PAUSED outcome writes to ``paused_output`` and its fingerprint. COMPLETED and SKIPPED drop
        them; QUEUED and FAILED leave them, as the budget does, for a later run with the same fingerprint."""
        terminal = status in _TERMINAL
        patch = (
            StageStatePatch(
                fingerprint=fingerprint, output=output, reason=reason, finished_at_ms=self._clock_ms(), worker_id=None,
                superseded=superseded, **self._terminal_marks(job.stage),
                **({} if status is ProgressStatus.FAILED else _NOTHING_PAUSED),
            )
            if terminal
            else StageStatePatch(reason=reason, worker_id=None, **(paused or {}))
        )
        if await self._states.cas(
            job.state_key, expected=ProgressStatus.IN_PROGRESS, new=status, patch=patch, expected_attempt=attempt
        ):
            if terminal:
                await self._publish_followers(job, attempt)
            return True
        current = await self._states.get(job.state_key)
        if (
            current is not None
            and not isinstance(current.status, ForeignStatus)
            and current.status not in _TERMINAL
            and current.attempt == attempt
            and await self._states.cas(
                job.state_key, expected=current.status, new=status, patch=patch, expected_attempt=attempt
            )
        ):
            if terminal:
                await self._publish_followers(job, attempt)
            return True
        self._logger.debug(
            "Stage job %s (attempt %d) could not record %s; its state is now %s (attempt %s)",
            job.job_id,
            attempt,
            status.value,
            current.status.value if current else "missing",
            current.attempt if current else "-",
        )
        self._count(job.stage, "duplicate")
        # Superseded, not a duplicate delivery: another run owns the state (a later note wins over _count's).
        note(outcome="skipped", reason="superseded", owner_attempt=current.attempt if current else None)
        return False
