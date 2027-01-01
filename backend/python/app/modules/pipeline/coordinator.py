"""Decides what runs next. A library the stage worker and the ingress path call, not a service.

Every dispatch is claimed in the state store before it is published: a unique insert for
a new ``(revision, stage)``, or a single-statement CAS from a terminal status to QUEUED.
So concurrent upstream completions dispatch a stage exactly once, and re-running an
upstream re-evaluates its successors, whose fingerprint check decides whether any work
happens. A claim whose publish fails is released so the caller's retry claims it again;
if even the release fails, the state stays QUEUED and the sweeper publishes it.
"""

import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol
from uuid import uuid4

from app.config.constants.arangodb import ProgressStatus
from app.core.org_context import for_org
from app.modules.pipeline.models import (
    FollowerJob,
    ForeignStatus,
    Priority,
    RecordView,
    StageJob,
    StageOutcome,
    StageResult,
    StageState,
    StageStatePatch,
)
from app.modules.pipeline.pause_store import PauseStore
from app.modules.pipeline.policy import PipelinePolicy
from app.modules.pipeline.publisher import PublisherNotBoundError
from app.modules.pipeline.registry import StageRegistry
from app.modules.pipeline.stage import HeadlineStatusWriter, Stage, StageStateStore
from app.services.messaging.work_hold import work_held
from app.services.resource_governor.models import ParseTier
from app.utils.logging_fields import log_once

STAGE_JOB_EVENT = "stageJob"
# A published job still QUEUED after this long may have been lost by the broker (a trimmed stream).
REPUBLISH_BACKSTOP_MS = 6 * 3600 * 1000

_DONE = frozenset({ProgressStatus.COMPLETED, ProgressStatus.SKIPPED})
# A state in one of these may be claimed (moved to QUEUED) by a later dispatch or a redrive.
_CLAIMABLE = frozenset(
    {
        ProgressStatus.NOT_STARTED,
        ProgressStatus.COMPLETED,
        ProgressStatus.SKIPPED,
        ProgressStatus.FAILED,
        ProgressStatus.PAUSED,
    }
)


_UNFINISHED = frozenset({ProgressStatus.FAILED, ProgressStatus.PAUSED, ProgressStatus.NOT_STARTED})


class EventPublisher(Protocol):
    async def send_event(
        self, topic: str, event_type: str, payload: dict[str, Any], key: str | None = None
    ) -> bool: ...


class StagePublishError(Exception):
    def __init__(self, job_id: str) -> None:
        super().__init__(f"broker did not accept stage job {job_id}")
        self.job_id = job_id


class FollowerRedrive(StrEnum):
    """What ``Coordinator.redrive_for_followers`` did."""

    NOT_APPLICABLE = "not_applicable"  # the stage is not registered: the settle removes the marker
    SKIPPED = "skipped"  # the stage does not apply to the representative: recorded SKIPPED
    CLAIMED = "claimed"  # claimed and published (or left claimed for the sweep to publish)
    REFUSED = "refused"  # another run owns the state, or it is not claimable
    UNRECORDED = "unrecorded"  # the runtime never saw this revision
    HELD = "held"  # this installation starts no such run (``may_run_for_followers``): nothing was written
    PUT_OFF = "put_off"  # a state of the revision names another organization: nothing was written


@dataclass(frozen=True)
class Representative:
    """The one owed copy a redrive is bound to: its record, its connector, and its tier when known."""

    record_id: str
    connector_id: str
    tier: ParseTier | None = None


class FollowerPublishing(Protocol):
    async def publish(self, job: FollowerJob) -> bool: ...

    async def mark_published(self, state: StageState) -> None: ...


class StageBudgetResetError(Exception):
    """A user's reindex could not start the stage's send budget over (the pause store was unreadable). A spent budget is kept for 90 days
    (a sliding TTL), so letting the run go on would fail it again with no send and nothing to show the reindex did not take: the claim
    is released and the reindex fails, for the user to retry."""

    def __init__(self, job_id: str) -> None:
        super().__init__(f"the send budget of stage job {job_id} could not be reset; the reindex did not start")
        self.job_id = job_id


@dataclass(frozen=True)
class SweepReport:
    scanned: int
    republished: int
    reclaimed: int
    # Stale states with no organisation: left alone, never run unscoped.
    skipped_no_org: int = 0
    # Follower chains republished from a standing ``followers_due``.
    followers_republished: int = 0


def _now_ms() -> int:
    return int(time.time() * 1000)


class Coordinator:
    def __init__(
        self,
        registry: StageRegistry,
        states: StageStateStore,
        headlines: HeadlineStatusWriter,
        producer: EventPublisher,
        *,
        # May be async: the org's AI mode is read through the resolver.
        policy_for: Callable[[str], PipelinePolicy | Awaitable[PipelinePolicy]],
        logger: logging.Logger,
        clock_ms: Callable[[], int] = _now_ms,
        pause_store: PauseStore | None = None,
        stage_enabled: Callable[[str, str], bool] | None = None,
        followers: FollowerPublishing | None = None,
        may_run_for_followers: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        super().__init__()
        # ``(stage, org_id)``: a stage off for an org is never claimed, skipped, published or swept for it.
        self._stage_enabled = stage_enabled or (lambda _stage, _org: True)
        # Asked before each classification run for copies (``followers.may_run_for_followers``); without it every run may start.
        self._may_run_for_followers = may_run_for_followers
        self._followers = followers
        # Where a revision's pause budget lives; only a forced claim starts it over (``pause_budget``).
        self._pause_store = pause_store
        self._registry = registry
        self._states = states
        self._headlines = headlines
        self._producer = producer
        self._policy_for = policy_for
        self._logger = logger
        self._clock_ms = clock_ms

    async def on_external_done(
        self,
        stage: str,
        view: RecordView,
        *,
        priority: Priority,
        trigger: str,
        force: bool = False,
        keep_claim_on_publish_failure: bool = False,
        defer: frozenset[str] = frozenset(),
        reason: str | None = None,
        record_events: bool = False,
    ) -> list[str]:
        """A prerequisite produced outside the stage runtime finished for this revision.

        ``reason`` is kept on the prerequisite's new state: the indexer names the steps the org's AI mode skipped
        while the record was parsed and embedded (``ai_mode[...]``).

        ``keep_claim_on_publish_failure`` is for callers that cannot cheaply retry (the
        record is already searchable): a job the broker refused stays QUEUED for the
        sweeper instead of failing the caller. Stages in ``defer`` are left without a
        state, as if never reached, until something redrives them. ``record_events`` is
        carried on the jobs dispatched from here and on their successors' (``StageJob.record_events``).
        """
        if not self._registry.is_external(stage):
            raise ValueError(f"{stage!r} is not an external prerequisite")
        job = self._job_for(stage, 1, view, priority=priority, trigger=trigger, force=force)
        state = StageState.from_job(job, ProgressStatus.COMPLETED, self._clock_ms(), reason=reason)
        if not await self._states.create_if_absent(state):
            existing = await self._states.get(state.key)
            # A row a newer release owns is left as it is, even by the prerequisite that names it.
            if existing is not None and not isinstance(existing.status, ForeignStatus) and existing.status not in _DONE:
                _ = await self._states.cas(
                    state.key,
                    expected=existing.status,
                    new=ProgressStatus.COMPLETED,
                    patch=StageStatePatch.dispatch(job),
                )
        return await self._dispatch_after(
            stage, view, priority=priority, force=force, keep_claim=keep_claim_on_publish_failure, defer=defer,
            record_events=record_events,
        )

    async def on_stage_done(self, job: StageJob, result: StageResult) -> list[str]:
        """Called by the worker after the stage's own state is terminal and before it ACKs."""
        if result.outcome not in (StageOutcome.COMPLETED, StageOutcome.SKIPPED):
            return []
        if result.record_view is None:
            raise ValueError(f"stage {job.stage!r} finished without a record view; successors cannot be evaluated")
        return await self._dispatch_after(
            job.stage, result.record_view, priority=job.priority, force=job.force, record_events=job.record_events
        )

    async def redrive(
        self,
        view: RecordView,
        stage: str,
        *,
        priority: Priority,
        force: bool,
        only_from: frozenset[ProgressStatus] | None = None,
        keep_claim_on_publish_failure: bool = False,
        record_events: bool = False,
    ) -> str | None:
        """Re-dispatch one stage for one revision; None when it is already queued or running, or a newer
        release owns its state. With ``only_from``, the claim itself refuses a state whose status is not in
        the set (NOT_STARTED there also lets a missing state be created), so a stage that finished since the
        caller looked is not queued again. With ``keep_claim_on_publish_failure`` a refused publish leaves the
        claim QUEUED and unpublished, for the sweep to publish, instead of releasing it and raising."""
        target = self._registry.get(stage)
        if not self._stage_enabled(target.name, view.org_id):
            return None
        job = self._job_for(
            target.name, target.version, view, priority=priority, trigger="redrive", force=force, record_events=record_events
        )
        claimed_from = await self._claim(job, only_from)
        if claimed_from is None:
            return None
        await self._publish(job, release_to=None if keep_claim_on_publish_failure else claimed_from)
        if target.headline is not None:
            _ = await self._headlines.set_headline(view.record_ids, target.headline, ProgressStatus.QUEUED, rev=view.rev)
        return job.job_id

    async def redrive_for_followers(
        self, virtual_record_id: str, rev: str, stage: str, representative: Representative, *, org_id: str
    ) -> FollowerRedrive:
        """Re-run a stage for a revision whose state was superseded (or never made), bound to ONE owed copy.

        The run makes one model call and writes the representative's output; the other copies then settle
        from the resulting COMPLETED state through its follower job. A stage that is not registered returns
        ``NOT_APPLICABLE``. One that does not apply to the representative's view is recorded SKIPPED (not
        superseded). Otherwise it claims from ``{NOT_STARTED, missing, SKIPPED with superseded}`` only: never
        from FAILED (its copies follow the revision's next outcome) and never from COMPLETED. BULK priority,
        not forced, and a refused publish leaves the claim for the sweep. ``org_id`` is the copies' organization.
        ``HELD`` and ``PUT_OFF`` write nothing: the copies stay owed."""
        if not self._registry.has(stage):
            return FollowerRedrive.NOT_APPLICABLE
        states = await self._states.get_many(virtual_record_id, rev)
        origin = next((s for s in states.values() if not isinstance(s.status, ForeignStatus)), None)
        if origin is None:
            return FollowerRedrive.UNRECORDED
        base = origin.to_job().view
        view = base.model_copy(
            update={
                "record_ids": (representative.record_id,),
                "connector_id": representative.connector_id,
                "tier": representative.tier or base.tier,
            }
        )
        target = self._registry.get(stage)
        existing = states.get(stage)
        if existing is not None and (
            isinstance(existing.status, ForeignStatus)
            or not (existing.status is ProgressStatus.NOT_STARTED or (
                existing.status is ProgressStatus.SKIPPED and existing.superseded
            ))
        ):
            return FollowerRedrive.REFUSED
        by_policy = not getattr(target, "runs_when_not_applicable", False)
        if by_policy and self._may_run_for_followers is not None and not await self._may_run_for_followers():
            if log_once("followers:held"):
                self._logger.warning(
                    "Copies that need a new classification keep waiting: with this graph store, one is started for them only"
                    " when the installation has exactly one organization"
                )
            return FollowerRedrive.HELD
        if any(s.org_id and s.org_id != org_id for s in states.values()):
            return FollowerRedrive.PUT_OFF
        if by_policy:
            policy = await self._policy(view.org_id)
            if not target.applies(view, policy):
                skipped = await self._skip_for_followers(target, view, existing, policy.skip_reason(target.name))
                return FollowerRedrive.SKIPPED if skipped else FollowerRedrive.REFUSED
        job = self._job_for(
            target.name, target.version, view, priority=Priority.BULK, trigger="followers", force=False
        )
        only_from = frozenset({ProgressStatus.NOT_STARTED, ProgressStatus.SKIPPED})
        if await self._claim(job, only_from) is None:
            return FollowerRedrive.REFUSED
        await self._publish(job, release_to=None)
        if target.headline is not None:
            _ = await self._headlines.set_headline(view.record_ids, target.headline, ProgressStatus.QUEUED, rev=view.rev)
        return FollowerRedrive.CLAIMED

    async def _skip_for_followers(
        self, stage: Stage[Any], view: RecordView, existing: StageState | None, reason: str
    ) -> bool:
        """End the stage SKIPPED (not superseded) for a revision it does not apply to, as a terminal outcome:
        ``followers_due`` is written with it, so the copies settle as genuinely SKIPPED. False when another writer
        changed the state first: nothing was written, so nothing of this call settles the copies."""
        job = self._job_for(stage.name, stage.version, view, priority=Priority.BULK, trigger="followers", force=False)
        marks = StageStatePatch(
            reason=reason, superseded=False, followers_due=True, followers_after_key=None, published_at_ms=None
        )
        if existing is None:
            state = StageState.from_job(job, ProgressStatus.SKIPPED, self._clock_ms(), reason=reason).model_copy(
                update={"followers_due": True}
            )
            if not await self._states.create_if_absent(state):
                return False
            attempt = 0
        else:
            if not await self._states.cas(
                job.state_key, expected=existing.status, new=ProgressStatus.SKIPPED, patch=marks,
                expected_attempt=existing.attempt,
            ):
                return False
            attempt = existing.attempt
        if stage.headline is not None:
            _ = await self._headlines.set_headline(
                view.record_ids, stage.headline, ProgressStatus.SKIPPED, rev=view.rev, reason=reason
            )
        if self._followers is not None:
            _ = await self._followers.publish(
                FollowerJob(
                    org_id=view.org_id, virtual_record_id=view.virtual_record_id, rev=view.rev, stage=stage.name,
                    row=True, attempt=attempt,
                )
            )
        return True

    def stage_names(self) -> tuple[str, ...]:
        """The runnable stages, in dependency order."""
        return self._registry.names()

    async def has_seen_revision(self, virtual_record_id: str, rev: str) -> bool:
        """Whether an external prerequisite was recorded for this revision, i.e. the
        indexer's hand-off reached the runtime and its successors are the runtime's
        (or the sweeper's) to dispatch."""
        states = await self._states.get_many(virtual_record_id, rev)
        return any(self._recorded(s) for s in states.values())

    async def redrive_revision(
        self,
        virtual_record_id: str,
        rev: str,
        stages: Sequence[str],
        *,
        priority: Priority,
        force: bool,
        only_unfinished: bool = False,
        recover_missing: bool = False,
        defer: frozenset[str] = frozenset(),
        keep_claim_on_publish_failure: bool = False,
        record_events: bool = False,
    ) -> list[str] | None:
        """Re-dispatch ``stages`` for a revision the runtime has seen, from what its external
        prerequisite recorded. None when it has not seen the revision: the caller reindexes
        instead, which dispatches every stage. With ``only_unfinished``, only a stage whose state
        is FAILED, PAUSED or NOT_STARTED (a claim released after a refused publish) is dispatched: a finished stage is left alone (a claim writes its
        headline status and its finish clears the record's ``reason``), and a stage with no state
        (classification deferred to first use) stays deferred. With ``recover_missing``, a stage with
        no state whose prerequisites are done is an unfinished hand-off (the process stopped between
        the embed record and the dispatch): it goes through the same applicability check as a normal
        dispatch (a stage that does not apply is recorded SKIPPED) and is dispatched otherwise, except
        the stages in ``defer``. The statuses are enforced again by the claim, not only by this snapshot."""
        states = await self._states.get_many(virtual_record_id, rev)
        recorded = [s for s in states.values() if self._recorded(s)]
        if not recorded:
            return None
        origin = next((s for s in recorded if not isinstance(s.status, ForeignStatus)), None)
        if origin is None:
            # A newer release recorded the revision and owns its stages. None would make the caller reindex it
            # from scratch, so this asks for nothing instead.
            self._logger.info(
                "Not re-running stages %s for %s:%s: a newer release recorded this revision", list(stages),
                virtual_record_id, rev,
            )
            return []
        view = origin.to_job().view
        dispatched: list[str] = []
        by_stage = {s.stage: s for s in states.values()}
        policy = await self._policy(view.org_id)
        for stage in stages:
            if not self._registry.has(stage):
                self._logger.warning("Cannot re-run unknown stage %r for %s", stage, virtual_record_id)
                continue
            if not self._stage_enabled(stage, view.org_id):
                continue
            only_from: frozenset[ProgressStatus] | None = None
            if only_unfinished:
                only_from = _UNFINISHED
                present = by_stage.get(stage)
                if present is not None and present.status not in only_from:
                    continue
                if present is not None:
                    target = self._registry.get(stage)
                    runs_anyway = getattr(target, "runs_when_not_applicable", False) and not policy.off_by_ai_mode(stage)
                    if not runs_anyway and not target.applies(view, policy):
                        # Turned off since it was queued (or never applicable): it ends SKIPPED, as a normal dispatch
                        # would have left it, instead of being claimed back to run and spend a model call. A stage the
                        # AI mode turned off is never run to clear its output: the mode may allow it again.
                        await self._skip_unfinished(target, present, view, policy)
                        continue
                if present is None:
                    target = self._registry.get(stage)
                    if not recover_missing or stage in defer or not all(
                        req in by_stage and by_stage[req].status in _DONE for req in target.requires
                    ):
                        continue
                    if not target.applies(view, policy):
                        await self._skip(target, view, policy, priority=priority, trigger="redrive")
                        by_stage = {s.stage: s for s in (await self._states.get_many(virtual_record_id, rev)).values()}
                        continue
                    only_from = frozenset({ProgressStatus.NOT_STARTED})
            job_id = await self.redrive(
                view, stage, priority=priority, force=force, only_from=only_from,
                keep_claim_on_publish_failure=keep_claim_on_publish_failure, record_events=record_events,
            )
            if job_id is not None:
                dispatched.append(job_id)
        return dispatched

    def _recorded(self, state: StageState) -> bool:
        """An external prerequisite finished for the revision: here, or in a newer release (a foreign status)."""
        return self._registry.is_external(state.stage) and (
            isinstance(state.status, ForeignStatus) or state.status in _DONE
        )

    async def sweep(
        self,
        *,
        queued_older_than_ms: int,
        limit: int,
        republish_after_ms: int = REPUBLISH_BACKSTOP_MS,
        in_progress_older_than_ms: int | None = None,
        is_job_active: Callable[[str], Awaitable[bool]] | None = None,
    ) -> SweepReport:
        """Re-publish claims that never reached the broker or paused jobs whose message was lost,
        and reclaim jobs whose worker is gone.

        Callers run this under the cluster-wide recovery lease, so one sweeper acts at a time.
        A running job untouched for ``in_progress_older_than_ms`` is reclaimed once
        ``is_job_active`` says nobody runs it or, without that check, once it is also past its
        stage's budget: the worker times a run out at its budget, and the attempt fence
        refuses a late settle.
        """
        now = self._clock_ms()
        scanned = republished = reclaimed = skipped_no_org = 0

        def has_org(state: StageState) -> bool:
            # The follow-ups below are org-scoped; a state naming no org is skipped, never run unscoped.
            nonlocal skipped_no_org
            if state.org_id:
                return True
            skipped_no_org += 1
            self._logger.warning("Stage sweep: state %s has no organisation and is skipped", state.key)
            return False

        async def still_held(state: StageState) -> bool:
            # Touched, so that the oldest page this reads is not the same held states every time.
            # shortcut: one page a pass, so many thousands of held states delay the recovery of others' lost claims; read more pages then.
            with for_org(state.org_id, job="stage_sweep"):
                if not await work_held(state.org_id, state.connector_id, models=True):
                    return False
                # As an unpublished claim, a paused one too: the first pass after the hold sends it, not one a whole backstop later.
                _ = await self._states.cas(
                    state.key, expected=state.status, new=ProgressStatus.QUEUED, patch=StageStatePatch(published_at_ms=None),
                    expected_attempt=state.attempt,  # not a newer run's own pause
                )
                return True

        queued = await self._states.stale(
            statuses=(ProgressStatus.QUEUED,), updated_before_ms=now - queued_older_than_ms, limit=limit
        )
        for state in queued:
            scanned += 1
            if not self._registry.has(state.stage) or not has_org(state):
                continue
            if not self._stage_enabled(state.stage, state.org_id):
                await self._move_back(state, ProgressStatus.QUEUED)
                continue
            if state.published_at_ms is not None and now - state.published_at_ms < republish_after_ms:
                # On the broker, waiting its turn behind the backlog.
                continue
            if await still_held(state):
                continue
            job = state.to_job()
            with for_org(state.org_id, job="stage_sweep"):
                if await self._send(job):
                    await self._mark_published(job)
                    republished += 1
        # A paused job rewrites its state every time it comes back (at least every few minutes),
        # so one untouched for the republish backstop has lost its message.
        paused = await self._states.stale(
            statuses=(ProgressStatus.PAUSED,), updated_before_ms=now - republish_after_ms, limit=limit
        )
        for state in paused:
            scanned += 1
            if not self._registry.has(state.stage) or not has_org(state):
                continue
            # Before the hold: a held state is requeued, and a stage that is off keeps its states as they are.
            if not self._stage_enabled(state.stage, state.org_id):
                await self._move_back(state, ProgressStatus.PAUSED)
                continue
            if await still_held(state):
                continue
            job = state.to_job()
            with for_org(state.org_id, job="stage_sweep"):
                if await self._states.cas(
                    state.key, expected=ProgressStatus.PAUSED, new=ProgressStatus.QUEUED
                ) and await self._send(job):
                    await self._mark_published(job)
                    republished += 1
        if in_progress_older_than_ms is not None:
            running = await self._states.stale(
                statuses=(ProgressStatus.IN_PROGRESS,),
                updated_before_ms=now - in_progress_older_than_ms,
                limit=limit,
            )
            for state in running:
                scanned += 1
                if not self._registry.has(state.stage) or not has_org(state):
                    continue
                if not self._stage_enabled(state.stage, state.org_id):
                    await self._move_back(state, ProgressStatus.IN_PROGRESS)
                    continue
                job = state.to_job()
                if is_job_active is not None:
                    if await is_job_active(job.job_id):
                        continue
                elif now - state.updated_at_ms <= self._registry.get(state.stage).budget_s * 1000:
                    continue
                with for_org(state.org_id, job="stage_sweep"):
                    reclaimed_state = await self._states.cas(
                        state.key,
                        expected=ProgressStatus.IN_PROGRESS,
                        new=ProgressStatus.QUEUED,
                        patch=StageStatePatch(worker_id=None, reason="re-dispatched: worker lost"),
                    )
                    if reclaimed_state and await self._send(job):
                        await self._mark_published(job)
                        reclaimed += 1
        followers_republished = 0
        if self._followers is not None:
            # A follower chain that has not finished: its message may be lost, or the worker may have
            # stopped between the terminal CAS and the publish. Resumes from ``followers_after_key``.
            standing = await self._states.followers_due(updated_before_ms=now - queued_older_than_ms, limit=limit)
            for state in standing:
                scanned += 1
                if not self._registry.has(state.stage) or not has_org(state):
                    continue
                if state.published_at_ms is not None and now - state.published_at_ms < republish_after_ms:
                    continue
                with for_org(state.org_id, job="stage_sweep"):
                    if await self._followers.publish(
                        FollowerJob(
                            org_id=state.org_id or "", virtual_record_id=state.virtual_record_id, rev=state.rev,
                            stage=state.stage, after_key=state.followers_after_key or "", row=True,
                            attempt=state.attempt,
                        )
                    ):
                        await self._followers.mark_published(state)
                        followers_republished += 1
        return SweepReport(
            scanned=scanned, republished=republished, reclaimed=reclaimed, skipped_no_org=skipped_no_org,
            followers_republished=followers_republished,
        )

    async def _move_back(self, state: StageState, status: ProgressStatus) -> None:
        """Keep a state of a stage turned off for its org in ``status``, for the sweep to take up again once the stage
        is back on, but stamp it now: the scan reads the oldest states first, so one left as it was would hold every
        newer job, of any org, out of each pass once there are ``limit`` of them."""
        with for_org(state.org_id, job="stage_sweep"):
            _ = await self._states.cas(state.key, expected=status, new=status)

    async def _dispatch_after(
        self,
        upstream: str,
        view: RecordView,
        *,
        priority: Priority,
        force: bool,
        keep_claim: bool = False,
        defer: frozenset[str] = frozenset(),
        record_events: bool = False,
    ) -> list[str]:
        policy = await self._policy(view.org_id)
        published: list[str] = []
        frontier = [upstream]
        evaluated: set[str] = set()
        while frontier:
            done = frontier.pop(0)
            for stage in self._registry.successors(done):
                if stage.name in evaluated:
                    continue
                states = await self._states.get_many(view.virtual_record_id, view.rev)
                # Asked after the read, so a stage turned off while it ran is not recorded SKIPPED for the org.
                if not self._stage_enabled(stage.name, view.org_id):
                    evaluated.add(stage.name)
                    # Not run while off, but what it already finished for the revision still lets the stages after it run.
                    if stage.name in states and states[stage.name].status in _DONE:
                        frontier.append(stage.name)
                    continue
                if not all(req in states and states[req].status in _DONE for req in stage.requires):
                    # The last prerequisite to finish dispatches it.
                    continue
                evaluated.add(stage.name)
                if stage.name in defer:
                    continue
                if not stage.applies(view, policy):
                    await self._skip(stage, view, policy, priority=priority, trigger=done)
                    frontier.append(stage.name)
                    continue
                job = self._job_for(
                    stage.name, stage.version, view, priority=priority, trigger=done, force=force, record_events=record_events
                )
                claimed_from = await self._claim(job)
                if claimed_from is not None:
                    await self._publish(job, release_to=None if keep_claim else claimed_from)
                    published.append(job.job_id)
                    if stage.headline is not None:
                        _ = await self._headlines.set_headline(
                            view.record_ids, stage.headline, ProgressStatus.QUEUED, rev=view.rev
                        )
        return published

    async def _policy(self, org_id: str) -> PipelinePolicy:
        policy = self._policy_for(org_id)
        return await policy if inspect.isawaitable(policy) else policy

    async def _skip_unfinished(
        self, stage: Stage[Any], state: StageState, view: RecordView, policy: PipelinePolicy
    ) -> None:
        """End a FAILED, PAUSED or never-started stage that does not apply as SKIPPED, while it is still in that status."""
        reason = policy.skip_reason(stage.name)
        # A terminal outcome: a stage whose copies follow it carries their obligation in the same write, as the
        # worker's settlement does, and its follower job goes out (``followers_due`` stands for the sweep otherwise).
        from app.modules.pipeline.followers import (
            FOLLOWER_STAGES,  # followers imports this module
        )

        follows = stage.name in FOLLOWER_STAGES
        marks = StageStatePatch(
            # What a pause kept goes too, as when the worker settles a skip.
            reason=reason, paused_output=None, paused_fingerprint=None,
            **({"followers_due": True, "followers_after_key": None, "published_at_ms": None} if follows else {}),
        )
        if not await self._states.cas(state.key, expected=state.status, new=ProgressStatus.SKIPPED, patch=marks):
            return
        if stage.headline is not None:
            _ = await self._headlines.set_headline(
                view.record_ids, stage.headline, ProgressStatus.SKIPPED, rev=view.rev, reason=reason
            )
        if follows and self._followers is not None:
            _ = await self._followers.publish(
                FollowerJob(
                    org_id=view.org_id, virtual_record_id=view.virtual_record_id, rev=view.rev, stage=stage.name,
                    row=True, attempt=state.attempt,
                )
            )

    async def _skip(
        self, stage: Stage[Any], view: RecordView, policy: PipelinePolicy, *, priority: Priority, trigger: str
    ) -> None:
        job = self._job_for(stage.name, stage.version, view, priority=priority, trigger=trigger, force=False)
        reason = policy.skip_reason(stage.name)
        # A stage that already produced output for this revision keeps it.
        if await self._states.create_if_absent(
            StageState.from_job(job, ProgressStatus.SKIPPED, self._clock_ms(), reason=reason)
        ) and stage.headline is not None:
            _ = await self._headlines.set_headline(
                view.record_ids, stage.headline, ProgressStatus.SKIPPED, rev=view.rev, reason=reason
            )

    async def _claim(
        self, job: StageJob, only_from: frozenset[ProgressStatus] | None = None
    ) -> ProgressStatus | None:
        """Claim ``job``'s state for dispatch; returns the status it was claimed from, or None.

        A forced claim (a user's redrive) gives the revision a fresh pause budget; an automatic one keeps it,
        so a revision whose budget is spent cannot start over by being dispatched again."""
        # The claim clears the stage's reason; a failed reset puts the earlier one back.
        previous = await self._states.get(job.state_key) if job.force and self._pause_store is not None else None
        claimed = await self._claim_state(job, only_from)
        if claimed is None:
            return None
        claimed_from, claimed_attempt = claimed
        if job.force and self._pause_store is not None:
            try:
                await self._pause_store.reset(job.budget_key, attempt=claimed_attempt, run_prefix=f"{job.state_key}@")
            except Exception:
                self._logger.exception("Could not reset the pause budget of %s; releasing the claim", job.state_key)
                try:
                    await self._states.cas(
                        job.state_key, expected=ProgressStatus.QUEUED, new=claimed_from,
                        patch=StageStatePatch(reason=previous.reason) if previous is not None else None,
                    )
                except Exception:  # The sweeper covers an unreleased claim.
                    self._logger.exception("Could not release the claim on stage job %s", job.job_id)
                raise StageBudgetResetError(job.job_id) from None
        return claimed_from

    async def _claim_state(
        self, job: StageJob, only_from: frozenset[ProgressStatus] | None = None
    ) -> tuple[ProgressStatus, int] | None:
        """The status the claim took the state from and its attempt (the runs up to it are over)."""
        if (only_from is None or ProgressStatus.NOT_STARTED in only_from) and await self._states.create_if_absent(
            StageState.from_job(job, ProgressStatus.QUEUED, self._clock_ms())
        ):
            return ProgressStatus.NOT_STARTED, 0
        existing = await self._states.get(job.state_key)
        allowed = _CLAIMABLE if only_from is None else _CLAIMABLE & only_from
        if existing is None or isinstance(existing.status, ForeignStatus) or existing.status not in allowed:
            return None
        if await self._states.cas(
            job.state_key,
            expected=existing.status,
            new=ProgressStatus.QUEUED,
            patch=StageStatePatch.dispatch(job),
        ):
            return existing.status, existing.attempt
        return None

    async def _publish(self, job: StageJob, *, release_to: ProgressStatus | None) -> None:
        """Publish a claimed job. If the broker refuses it, release the claim to ``release_to``
        and raise for the caller's retry, or with ``release_to=None`` keep it for the sweeper."""
        if await self._send(job):
            await self._mark_published(job)
            return
        if release_to is None:
            self._logger.warning("Stage job %s is claimed but not published; the sweeper will publish it", job.job_id)
            return
        released = False
        try:
            released = await self._states.cas(job.state_key, expected=ProgressStatus.QUEUED, new=release_to)
        except Exception:  # The sweeper covers an unreleased claim.
            self._logger.exception("Could not release the claim on stage job %s", job.job_id)
        if not released:
            self._logger.warning("Stage job %s stays QUEUED unpublished; the sweeper will publish it", job.job_id)
        raise StagePublishError(job.job_id)

    async def _mark_published(self, job: StageJob) -> None:
        # Lets the sweeper tell a job waiting on the broker from a claim that never reached it.
        # A worker may already have moved the state on, which is fine.
        _ = await self._states.cas(
            job.state_key,
            expected=ProgressStatus.QUEUED,
            new=ProgressStatus.QUEUED,
            patch=StageStatePatch(published_at_ms=self._clock_ms()),
        )

    async def _send(self, job: StageJob) -> bool:
        try:
            return await self._producer.send_event(
                self._registry.topic_for(job.stage),
                STAGE_JOB_EVENT,
                job.model_dump(mode="json", by_alias=True),
                key=job.connector_id,
            )
        except PublisherNotBoundError:  # No stage topics yet; the indexing service logs why.
            return False
        except Exception:  # Every broker failure means "not published".
            self._logger.exception("Publishing stage job %s failed", job.job_id)
            return False

    @staticmethod
    def _job_for(
        stage: str, version: int, view: RecordView, *, priority: Priority, trigger: str, force: bool,
        record_events: bool = False,
    ) -> StageJob:
        return StageJob.for_view(
            view, stage=stage, stage_version=version, priority=priority, trigger=trigger, force=force,
            force_id=uuid4().hex if force else None, record_events=record_events,
        )
