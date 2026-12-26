"""Coordinator: dispatch exactly once (UNIT-CO-01..06), release on publish failure, sweeper (UNIT-SWEEP-01..02)."""

import asyncio
import logging
from typing import ClassVar
from unittest.mock import AsyncMock

import pytest

from app import plugins
from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.coordinator import (
    STAGE_JOB_EVENT,
    Coordinator,
    StagePublishError,
)
from app.modules.pipeline.models import (
    HeadlineField,
    Priority,
    RecordView,
    StageJob,
    StageOutcome,
    StageResult,
    StageState,
    Workload,
    stage_state_key,
)
from app.modules.pipeline.policy import DEFAULT_POLICY, PipelinePolicy
from app.modules.pipeline.publisher import DeferredPublisher
from app.modules.pipeline.registry import StageRegistry
from app.services.messaging.work_hold import WORK_HOLD
from app.services.resource_governor.models import ParseTier
from tests.unit.modules.pipeline.fakes import (
    Clock,
    InMemoryStageStateStore,
    RecordingHeadlines,
    RecordingProducer,
)

VRID, REV = "vr-1", "rev-a"


class _Stage:
    name: ClassVar[str] = ""
    version: ClassVar[int] = 1
    requires: ClassVar[frozenset[str]] = frozenset()
    workload: ClassVar[Workload] = Workload.LLM
    headline: ClassVar[HeadlineField | None] = None
    budget_s: ClassVar[float] = 60.0
    applicable: ClassVar[bool] = True

    def applies(self, view: RecordView, policy: PipelinePolicy) -> bool:
        return self.applicable


def _stage(name: str, *requires: str, applicable: bool = True, headline: HeadlineField | None = None) -> _Stage:
    attrs = {"name": name, "requires": frozenset(requires), "applicable": applicable, "headline": headline}
    return type(f"Stage_{name}", (_Stage,), attrs)()


def _budget_key() -> str:
    """The key the classify stage's send budget of ``_view()`` is kept under."""
    return StageJob.for_view(_view(), stage="classify", stage_version=1, priority=Priority.BULK, trigger="t", force=False).budget_key


def _view(**overrides: object) -> RecordView:
    fields: dict[str, object] = {
        "org_id": "org-1",
        "virtual_record_id": VRID,
        "rev": REV,
        "record_ids": ("rec-1",),
        "connector_id": "conn-1",
        "tier": ParseTier.LIGHT,
        "text_digest": "t",
        "blocks_digest": "b",
        "text_chars": 10,
        "has_tables": False,
        "has_images": False,
    }
    fields.update(overrides)
    return RecordView.model_validate(fields)


class _Harness:
    def __init__(self, registry: StageRegistry, *, reject_next: int = 0) -> None:
        self.clock = Clock()
        self.states = InMemoryStageStateStore(self.clock)
        self.headlines = RecordingHeadlines()
        self.producer = RecordingProducer(reject_next=reject_next)
        self.coordinator = Coordinator(
            registry,
            self.states,
            self.headlines,
            self.producer,  # type: ignore[arg-type]
            policy_for=lambda _org: DEFAULT_POLICY,
            logger=logging.getLogger("test"),
            clock_ms=self.clock,
        )

    def status(self, stage: str) -> ProgressStatus | None:
        state = self.states.states.get(stage_state_key(VRID, REV, stage))
        return state.status if state else None

    def complete(self, stage: str, version: int = 1) -> StageJob:
        job = StageJob(
            stage=stage, stage_version=version, org_id="org-1", virtual_record_id=VRID, rev=REV,
            record_ids=("rec-1",), connector_id="conn-1", tier=ParseTier.LIGHT, priority=Priority.BULK,
            trigger="test", text_digest="t", blocks_digest="b", text_chars=10, has_tables=False, has_images=False,
        )
        self.states.put(StageState.from_job(job, ProgressStatus.COMPLETED, self.clock()))
        return job


def _classify_after_embed() -> StageRegistry:
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(_stage("classify", "embed", headline=HeadlineField.EXTRACTION))
    return registry


@pytest.mark.asyncio
async def test_a_linear_successor_is_dispatched_once() -> None:  # UNIT-CO-01
    h = _Harness(_classify_after_embed())
    first = await h.coordinator.on_external_done("embed", _view(), priority=Priority.INTERACTIVE, trigger="newRecord")
    second = await h.coordinator.on_external_done("embed", _view(), priority=Priority.INTERACTIVE, trigger="newRecord")
    assert first == [f"{VRID}:{REV}:classify@1"]
    assert second == []
    assert h.status("embed") is ProgressStatus.COMPLETED
    assert h.status("classify") is ProgressStatus.QUEUED
    [(topic, event_type, payload, key)] = h.producer.sent
    assert (topic, event_type, key) == ("pipeline.classify", STAGE_JOB_EVENT, "conn-1")
    # The record shows the stage as queued once its job is on the broker.
    assert [(w[1], w[2]) for w in h.headlines.writes] == [(HeadlineField.EXTRACTION, ProgressStatus.QUEUED)]
    assert StageJob.model_validate(payload).trigger == "embed"


@pytest.mark.asyncio
async def test_fan_in_is_dispatched_exactly_once_under_concurrency() -> None:  # UNIT-CO-02 / RACE-02
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(_stage("classify", "embed"))
    registry.register(_stage("entities", "embed"))
    registry.register(_stage("project-metadata", "classify", "entities"))
    h = _Harness(registry)
    classify, entities = h.complete("classify"), h.complete("entities")
    done = StageResult(outcome=StageOutcome.COMPLETED, record_view=_view())
    await asyncio.gather(*(h.coordinator.on_stage_done(classify if i % 2 else entities, done) for i in range(100)))
    assert len(h.producer.jobs("pipeline.project-metadata")) == 1
    assert h.status("project-metadata") is ProgressStatus.QUEUED


@pytest.mark.asyncio
async def test_a_stage_waits_for_its_last_prerequisite() -> None:
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(_stage("classify", "embed"))
    registry.register(_stage("entities", "embed"))
    registry.register(_stage("project-metadata", "classify", "entities"))
    h = _Harness(registry)
    classify = h.complete("classify")
    assert await h.coordinator.on_stage_done(classify, StageResult(outcome=StageOutcome.COMPLETED, record_view=_view())) == []
    assert h.status("project-metadata") is None


@pytest.mark.asyncio
async def test_an_inapplicable_stage_is_skipped_and_its_successors_still_run() -> None:  # UNIT-CO-03
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(_stage("classify", "embed", applicable=False, headline=HeadlineField.EXTRACTION))
    registry.register(_stage("summary-embed", "classify"))
    h = _Harness(registry)
    published = await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    assert h.status("classify") is ProgressStatus.SKIPPED
    assert published == [f"{VRID}:{REV}:summary-embed@1"]
    [(record_ids, field, status, rev, _reason)] = h.headlines.writes
    assert (record_ids, field, status, rev) == (("rec-1",), HeadlineField.EXTRACTION, ProgressStatus.SKIPPED, REV)


@pytest.mark.asyncio
async def test_re_running_an_upstream_re_claims_a_finished_successor_and_carries_force() -> None:  # UNIT-CO-04
    h = _Harness(_classify_after_embed())
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    classify_key = stage_state_key(VRID, REV, "classify")
    h.states.states[classify_key] = h.states.states[classify_key].model_copy(update={"status": ProgressStatus.COMPLETED})
    await h.coordinator.on_external_done(
        "embed", _view(), priority=Priority.INTERACTIVE, trigger="reindexRecord", force=True
    )
    assert h.status("classify") is ProgressStatus.QUEUED
    jobs = [StageJob.model_validate(p) for p in h.producer.jobs("pipeline.classify")]
    assert [job.force for job in jobs] == [False, True]
    assert jobs[-1].priority is Priority.INTERACTIVE


@pytest.mark.asyncio
async def test_a_request_that_asks_for_its_outcome_carries_the_flag_down_the_stages_it_leads_to() -> None:
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(_stage("classify", "embed"))
    registry.register(_stage("summary-embed", "classify"))
    h = _Harness(registry)
    await h.coordinator.on_external_done("embed", _view(rev="other"), priority=Priority.BULK, trigger="newRecord")
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord", record_events=True)
    plain, asked = (StageJob.model_validate(p) for p in h.producer.jobs("pipeline.classify"))
    assert (plain.rev, plain.record_events, asked.rev, asked.record_events) == ("other", False, REV, True)
    h.states.states[asked.state_key] = h.states.states[asked.state_key].model_copy(update={"status": ProgressStatus.COMPLETED})
    await h.coordinator.on_stage_done(asked, StageResult(outcome=StageOutcome.COMPLETED, record_view=_view()))
    [successor] = [StageJob.model_validate(p) for p in h.producer.jobs("pipeline.summary-embed")]
    assert successor.record_events is True
    # Not kept in the stage state: a job the sweep publishes again does not carry it.
    assert h.states.states[asked.state_key].to_job().record_events is False


@pytest.mark.parametrize("outcome", [StageOutcome.STALE, StageOutcome.RETRY, StageOutcome.PAUSED, StageOutcome.FAILED])
@pytest.mark.asyncio
async def test_only_a_finished_stage_dispatches_successors(outcome: StageOutcome) -> None:  # UNIT-CO-05
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(_stage("classify", "embed"))
    registry.register(_stage("summary-embed", "classify"))
    h = _Harness(registry)
    job = h.complete("classify")
    assert await h.coordinator.on_stage_done(job, StageResult(outcome=outcome, record_view=_view())) == []
    assert h.producer.sent == []


@pytest.mark.asyncio
async def test_a_finished_stage_without_a_record_view_is_a_bug() -> None:
    h = _Harness(_classify_after_embed())
    with pytest.raises(ValueError, match="record view"):
        await h.coordinator.on_stage_done(h.complete("embed"), StageResult(outcome=StageOutcome.COMPLETED))


@pytest.mark.asyncio
async def test_a_rejected_publish_releases_the_claim_so_a_retry_dispatches() -> None:  # UNIT-CO-06
    h = _Harness(_classify_after_embed(), reject_next=1)
    with pytest.raises(StagePublishError):
        await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    assert h.status("classify") is ProgressStatus.NOT_STARTED
    assert await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord") == [
        f"{VRID}:{REV}:classify@1"
    ]
    assert h.status("classify") is ProgressStatus.QUEUED


@pytest.mark.asyncio
async def test_an_unreleasable_claim_stays_queued_and_the_sweeper_publishes_it() -> None:  # UNIT-SWEEP-01
    h = _Harness(_classify_after_embed(), reject_next=1)
    original_cas = h.states.cas

    async def failing_release(key: str, **kwargs: object) -> bool:
        if kwargs.get("expected") is ProgressStatus.QUEUED:
            raise ConnectionError("graph unavailable")
        return await original_cas(key, **kwargs)  # type: ignore[arg-type]

    h.states.cas = failing_release  # type: ignore[method-assign]
    with pytest.raises(StagePublishError):
        await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    h.states.cas = original_cas  # type: ignore[method-assign]
    assert h.status("classify") is ProgressStatus.QUEUED and h.producer.sent == []

    assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 0
    h.clock.advance(61_000)
    assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 1
    assert len(h.producer.jobs("pipeline.classify")) == 1
    # The touch makes the next sweep wait a full interval.
    assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 0


@pytest.mark.asyncio
async def test_the_sweep_leaves_a_job_on_hold_until_the_hold_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.org_context import current_org_id, system
    from app.modules.pipeline.coordinator import REPUBLISH_BACKSTOP_MS

    hold = AsyncMock()
    hold.held.return_value = True
    monkeypatch.setitem(plugins._capabilities, WORK_HOLD, hold)
    h = _Harness(_classify_after_embed())
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    touched_for, cas = [], h.states.cas

    async def org_scoped_cas(*args: object, **kwargs: object) -> bool:
        touched_for.append(current_org_id())  # raises in the sweep's own system context, as the PostgreSQL store does
        return await cas(*args, **kwargs)

    monkeypatch.setattr(h.states, "cas", org_scoped_cas)
    for status in (ProgressStatus.QUEUED, ProgressStatus.PAUSED):
        key = stage_state_key(VRID, REV, "classify")
        h.states.states[key] = h.states.states[key].model_copy(update={"status": status, "published_at_ms": None})
        h.clock.advance(REPUBLISH_BACKSTOP_MS + 1)
        with system("stage_sweep"):
            assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 0
        assert touched_for
        # Touched: it does not fill the next pass's page.
        assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).scanned == 0
    hold.held.return_value = False
    h.clock.advance(60_001)  # the last one was paused: it does not wait for another backstop
    assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 1


@pytest.mark.asyncio
async def test_the_sweep_does_not_take_over_a_newer_runs_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.pipeline.coordinator import REPUBLISH_BACKSTOP_MS

    h = _Harness(_classify_after_embed())
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    key = stage_state_key(VRID, REV, "classify")
    h.states.states[key] = h.states.states[key].model_copy(update={"status": ProgressStatus.PAUSED, "attempt": 1})

    class Hold:
        async def held(self, *_: object, **__: object) -> bool:
            # Another run pauses the job while the sweep asks.
            h.states.states[key] = h.states.states[key].model_copy(update={"attempt": 2, "published_at_ms": 7})
            return True

    monkeypatch.setitem(plugins._capabilities, WORK_HOLD, Hold())
    h.clock.advance(REPUBLISH_BACKSTOP_MS + 1)
    await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)
    assert (h.states.states[key].status, h.states.states[key].published_at_ms) == (ProgressStatus.PAUSED, 7)


@pytest.mark.asyncio
async def test_a_claim_made_before_the_stage_topics_exist_waits_for_the_sweeper(caplog: pytest.LogCaptureFixture) -> None:
    # The indexing service binds the publisher only once the stage topics exist.
    h = _Harness(_classify_after_embed())
    coordinator = Coordinator(
        _classify_after_embed(),
        h.states,
        h.headlines,
        DeferredPublisher(),
        policy_for=lambda _org: DEFAULT_POLICY,
        logger=logging.getLogger("test"),
        clock_ms=h.clock,
    )
    with caplog.at_level(logging.ERROR):
        await coordinator.on_external_done(
            "embed", _view(), priority=Priority.BULK, trigger="newRecord", keep_claim_on_publish_failure=True
        )
        h.clock.advance(61_000)
        assert (await coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 0
    assert h.status("classify") is ProgressStatus.QUEUED
    assert not caplog.records


@pytest.mark.asyncio
async def test_the_sweeper_reclaims_a_running_job_only_when_its_lease_is_free() -> None:  # UNIT-SWEEP-02 / RACE-11
    h = _Harness(_classify_after_embed())
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    key = stage_state_key(VRID, REV, "classify")
    h.states.states[key] = h.states.states[key].model_copy(
        update={"status": ProgressStatus.IN_PROGRESS, "worker_id": "w1"}
    )
    h.clock.advance(3_600_000)
    active: set[str] = {f"{VRID}:{REV}:classify@1"}

    async def is_job_active(job_id: str) -> bool:
        return job_id in active

    report = await h.coordinator.sweep(
        queued_older_than_ms=60_000, limit=10, in_progress_older_than_ms=1_800_000, is_job_active=is_job_active
    )
    assert report.reclaimed == 0 and h.status("classify") is ProgressStatus.IN_PROGRESS
    active.clear()
    report = await h.coordinator.sweep(
        queued_older_than_ms=60_000, limit=10, in_progress_older_than_ms=1_800_000, is_job_active=is_job_active
    )
    assert report.reclaimed == 1
    assert h.status("classify") is ProgressStatus.QUEUED
    assert h.states.states[key].worker_id is None
    assert len(h.producer.jobs("pipeline.classify")) == 2


@pytest.mark.asyncio
async def test_without_a_liveness_check_a_running_job_is_reclaimed_on_age_past_its_budget() -> None:
    registry = _classify_after_embed()
    h = _Harness(registry)
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    key = stage_state_key(VRID, REV, "classify")
    h.states.states[key] = h.states.states[key].model_copy(
        update={"status": ProgressStatus.IN_PROGRESS, "worker_id": "w1"}
    )
    budget_ms = int(registry.get("classify").budget_s * 1000)
    # Older than the threshold but still inside the stage's budget: the run may be going.
    h.clock.advance(budget_ms // 2)
    report = await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10, in_progress_older_than_ms=1_000)
    assert report.reclaimed == 0 and h.status("classify") is ProgressStatus.IN_PROGRESS
    h.clock.advance(budget_ms)
    report = await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10, in_progress_older_than_ms=1_000)
    assert report.reclaimed == 1 and h.status("classify") is ProgressStatus.QUEUED
    assert h.states.states[key].worker_id is None


@pytest.mark.asyncio
async def test_redrive_re_queues_a_failed_stage_but_not_a_running_one() -> None:
    h = _Harness(_classify_after_embed())
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    key = stage_state_key(VRID, REV, "classify")
    h.states.states[key] = h.states.states[key].model_copy(update={"status": ProgressStatus.IN_PROGRESS})
    assert await h.coordinator.redrive(_view(), "classify", priority=Priority.INTERACTIVE, force=True) is None
    h.states.states[key] = h.states.states[key].model_copy(
        update={"status": ProgressStatus.FAILED, "reason": "LLM quota"}
    )
    assert await h.coordinator.redrive(_view(), "classify", priority=Priority.INTERACTIVE, force=True) == (
        f"{VRID}:{REV}:classify@1"
    )
    state = h.states.states[key]
    assert state.status is ProgressStatus.QUEUED and state.reason is None and state.force is True


@pytest.mark.asyncio
async def test_a_published_job_records_when_it_reached_the_broker() -> None:
    h = _Harness(_classify_after_embed())
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    state = h.states.states[stage_state_key(VRID, REV, "classify")]
    assert state.published_at_ms == h.clock()


@pytest.mark.asyncio
async def test_a_job_waiting_on_the_broker_is_not_republished_until_the_backstop() -> None:
    h = _Harness(_classify_after_embed())
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    h.clock.advance(3_600_000)
    assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 0
    h.clock.advance(6 * 3_600_000)
    assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 1
    assert len(h.producer.jobs("pipeline.classify")) == 2


@pytest.mark.asyncio
async def test_an_ingress_keeps_its_claim_when_the_broker_refuses() -> None:
    h = _Harness(_classify_after_embed(), reject_next=1)
    published = await h.coordinator.on_external_done(
        "embed", _view(), priority=Priority.BULK, trigger="newRecord", keep_claim_on_publish_failure=True
    )
    state = h.states.states[stage_state_key(VRID, REV, "classify")]
    assert published == [f"{VRID}:{REV}:classify@1"]
    assert state.status is ProgressStatus.QUEUED and state.published_at_ms is None
    h.clock.advance(61_000)
    assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 1


@pytest.mark.asyncio
async def test_a_redrive_marks_the_stage_queued_on_the_record() -> None:
    h = _Harness(_classify_after_embed())
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    key = stage_state_key(VRID, REV, "classify")
    h.states.states[key] = h.states.states[key].model_copy(update={"status": ProgressStatus.FAILED})
    h.headlines.writes.clear()
    await h.coordinator.redrive(_view(), "classify", priority=Priority.INTERACTIVE, force=True)
    assert h.headlines.writes == [(("rec-1",), HeadlineField.EXTRACTION, ProgressStatus.QUEUED, REV, None)]


@pytest.mark.asyncio
async def test_redrive_revision_rebuilds_the_job_from_the_external_prerequisite() -> None:
    h = _Harness(_classify_after_embed())
    await h.coordinator.on_external_done("embed", _view(text_digest="t-9"), priority=Priority.BULK, trigger="newRecord")
    key = stage_state_key(VRID, REV, "classify")
    h.states.states[key] = h.states.states[key].model_copy(update={"status": ProgressStatus.FAILED})
    dispatched = await h.coordinator.redrive_revision(
        VRID, REV, ["classify", "entities"], priority=Priority.INTERACTIVE, force=True
    )
    assert dispatched == [f"{VRID}:{REV}:classify@1"]
    job = StageJob.model_validate(h.producer.jobs("pipeline.classify")[-1])
    assert (job.text_digest, job.force, job.priority) == ("t-9", True, Priority.INTERACTIVE)


@pytest.mark.asyncio
async def test_redrive_revision_carries_the_record_events_flag_onto_the_job() -> None:
    h = _Harness(_classify_after_embed())
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    key = stage_state_key(VRID, REV, "classify")
    h.states.states[key] = h.states.states[key].model_copy(update={"status": ProgressStatus.FAILED})
    await h.coordinator.redrive_revision(
        VRID, REV, ["classify"], priority=Priority.BULK, force=False, only_unfinished=True, record_events=True
    )
    assert StageJob.model_validate(h.producer.jobs("pipeline.classify")[-1]).record_events is True


@pytest.mark.asyncio
async def test_redrive_revision_of_a_revision_never_seen_asks_for_a_reindex() -> None:
    h = _Harness(_classify_after_embed())
    assert await h.coordinator.redrive_revision(VRID, REV, ["classify"], priority=Priority.INTERACTIVE, force=True) is None
    assert h.producer.sent == []


@pytest.mark.asyncio
async def test_the_sweeper_republishes_a_paused_job_whose_message_was_lost() -> None:
    from app.modules.pipeline.coordinator import REPUBLISH_BACKSTOP_MS

    h = _Harness(_classify_after_embed())
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    key = stage_state_key(VRID, REV, "classify")
    h.states.states[key] = h.states.states[key].model_copy(update={"status": ProgressStatus.PAUSED})
    h.clock.advance(REPUBLISH_BACKSTOP_MS - 1)
    # Still cycling through the broker as far as anyone can tell.
    assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 0
    h.clock.advance(2)
    assert (await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)).republished == 1
    assert h.status("classify") is ProgressStatus.QUEUED
    assert len(h.producer.jobs("pipeline.classify")) == 2


@pytest.mark.asyncio
async def test_a_revision_is_seen_once_its_external_prerequisite_is_recorded() -> None:
    h = _Harness(_classify_after_embed())
    assert await h.coordinator.has_seen_revision(VRID, REV) is False
    await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="newRecord")
    assert await h.coordinator.has_seen_revision(VRID, REV) is True
    assert await h.coordinator.has_seen_revision(VRID, "another-rev") is False


@pytest.mark.asyncio
async def test_a_deferred_stage_is_left_for_a_redrive_and_its_siblings_still_run() -> None:
    registry = _classify_after_embed()
    registry.register(_stage("entities", "embed"))
    h = _Harness(registry)

    dispatched = await h.coordinator.on_external_done(
        "embed", _view(), priority=Priority.BULK, trigger="newRecord", defer=frozenset({"classify"})
    )

    assert dispatched == [f"{VRID}:{REV}:entities@1"]
    assert h.status("classify") is None
    assert h.headlines.writes == []
    # First use: an unforced redrive dispatches it from the embed state.
    assert await h.coordinator.redrive_revision(
        VRID, REV, ["classify"], priority=Priority.INTERACTIVE, force=False
    ) == [f"{VRID}:{REV}:classify@1"]
    assert StageJob.model_validate(h.producer.jobs("pipeline.classify")[-1]).force is False


@pytest.mark.asyncio
async def test_the_sweep_runs_each_follow_up_in_its_own_org_and_skips_a_state_with_none() -> None:
    from app.core.org_context import current_org_id, system
    from app.modules.pipeline.coordinator import REPUBLISH_BACKSTOP_MS

    h = _Harness(_classify_after_embed())
    seen: list[tuple[str, str]] = []
    cas, send = h.states.cas, h.coordinator._send

    async def recording_cas(key: str, **kwargs: object) -> bool:
        seen.append(("cas", current_org_id()))
        return await cas(key, **kwargs)  # type: ignore[arg-type]

    async def recording_send(job: StageJob) -> bool:
        seen.append(("send", current_org_id()))
        return await send(job)

    mark = h.coordinator._mark_published

    async def recording_mark(job: StageJob) -> None:
        seen.append(("mark", current_org_id()))
        await mark(job)

    h.states.cas, h.coordinator._send = recording_cas, recording_send  # type: ignore[method-assign]
    h.coordinator._mark_published = recording_mark  # type: ignore[method-assign]
    for org in ("org-a", "org-b", None):
        job = StageJob(
            stage="classify", stage_version=1, org_id="org-x", virtual_record_id=f"vr-{org}", rev=REV,
            record_ids=("rec-1",), connector_id="conn-1", tier=ParseTier.LIGHT, priority=Priority.BULK,
            trigger="test", text_digest="t", blocks_digest="b", text_chars=10, has_tables=False, has_images=False,
        )
        state = StageState.from_job(job, ProgressStatus.PAUSED, h.clock()).model_copy(update={"org_id": org})
        h.states.put(state)
    h.clock.advance(REPUBLISH_BACKSTOP_MS + 1)

    with system("stage_sweep_test"):
        report = await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)

    assert set(seen) == {("cas", "org-a"), ("cas", "org-b"), ("send", "org-a"), ("send", "org-b"),
                     ("mark", "org-a"), ("mark", "org-b")}
    assert (report.republished, report.skipped_no_org) == (2, 1)
    assert h.states.states[stage_state_key("vr-None", REV, "classify")].status is ProgressStatus.PAUSED


# ---- the pause budget survives automatic claims ---------------------------------------------------------

from app.modules.pipeline.pause_budget import PauseState  # noqa: E402
from app.modules.pipeline.pause_store import PauseStore  # noqa: E402


@pytest.mark.asyncio
async def test_pause_budget_survives_automatic_claims(fleet) -> None:
    """A forced claim (a user's redrive) deletes the revision's pause key, an automatic one (a dispatch after a
    prerequisite, a connector re-sync, the sweep) keeps it: a revision whose budget is spent cannot start over by being
    dispatched again."""
    registry = _classify_after_embed()
    h = _Harness(registry)
    store = PauseStore()
    coordinator = Coordinator(
        registry, h.states, h.headlines, h.producer,  # type: ignore[arg-type]
        policy_for=lambda _org: DEFAULT_POLICY, logger=logging.getLogger("test"), clock_ms=h.clock, pause_store=store,
    )
    view = _view()
    key = stage_state_key(VRID, REV, "classify")
    spent = PauseState(since_ms=h.clock(), charged=3, sends=3)
    await store.put(_budget_key(), spent)
    h.complete("embed")
    h.states.put(
        StageState.from_job(
            StageJob.for_view(view, stage="classify", stage_version=1, priority=Priority.BULK, trigger="t", force=False),
            ProgressStatus.FAILED, h.clock(),
        )
    )

    # automatic: the prerequisite finished again, and the stage is dispatched without force
    assert await coordinator.on_external_done("embed", view, priority=Priority.BULK, trigger="resync") == [f"{key}@1"]
    assert await store.get(_budget_key()) == spent

    # automatic: an unforced redrive (what the sweep and a re-index event do)
    h.states.put(h.states.states[key].model_copy(update={"status": ProgressStatus.FAILED}))
    assert await coordinator.redrive(view, "classify", priority=Priority.BULK, force=False) == f"{key}@1"
    assert await store.get(_budget_key()) == spent

    # forced: a user's redrive starts the budget over
    h.states.put(h.states.states[key].model_copy(update={"status": ProgressStatus.FAILED}))
    assert await coordinator.redrive(view, "classify", priority=Priority.BULK, force=True) == f"{key}@1"
    assert await store.get(_budget_key()) is None


@pytest.mark.asyncio
async def test_a_forced_claim_that_does_not_win_keeps_the_budget(fleet) -> None:
    registry = _classify_after_embed()
    h = _Harness(registry)
    store = PauseStore()
    coordinator = Coordinator(
        registry, h.states, h.headlines, h.producer,  # type: ignore[arg-type]
        policy_for=lambda _org: DEFAULT_POLICY, logger=logging.getLogger("test"), clock_ms=h.clock, pause_store=store,
    )
    view = _view()
    h.states.put(
        StageState.from_job(
            StageJob.for_view(view, stage="classify", stage_version=1, priority=Priority.BULK, trigger="t", force=False),
            ProgressStatus.IN_PROGRESS, h.clock(),
        )
    )
    await store.put(_budget_key(), PauseState(since_ms=h.clock(), charged=3, sends=4))
    assert await coordinator.redrive(view, "classify", priority=Priority.BULK, force=True) is None  # still running
    assert await store.get(_budget_key()) is not None


@pytest.mark.asyncio
async def test_a_forced_redrive_does_not_inherit_a_superseded_runs_reservation(fleet) -> None:
    """A run that crashed after reserving leaves its reservation behind. A forced redrive starts a fresh allowance: the
    reservation of that earlier run (a lower attempt) is dropped with the budget, not charged to the new one."""
    registry = _classify_after_embed()
    h = _Harness(registry)
    store = PauseStore()
    coordinator = Coordinator(
        registry, h.states, h.headlines, h.producer,  # type: ignore[arg-type]
        policy_for=lambda _org: DEFAULT_POLICY, logger=logging.getLogger("test"), clock_ms=h.clock, pause_store=store,
    )
    view = _view()
    key = stage_state_key(VRID, REV, "classify")
    job = StageJob.for_view(view, stage="classify", stage_version=1, priority=Priority.BULK, trigger="t", force=False)
    failed = StageState.from_job(job, ProgressStatus.FAILED, h.clock()).model_copy(update={"attempt": 3})
    h.states.put(failed)
    await store.put(_budget_key(), PauseState(since_ms=h.clock(), sends=2))
    assert await store.reserve(
        _budget_key(), attempt=3, run=f"{key}@3", cap=3, per_run=3, now_ms=h.clock(), stale_ms=10**9
    ) == 1  # then it crashed

    assert await coordinator.redrive(view, "classify", priority=Priority.BULK, force=True) == f"{key}@1"

    # the next run (attempt 4), live or long after, is granted the full allowance
    assert await store.reserve(_budget_key(), attempt=4, cap=3, per_run=3, now_ms=h.clock() + 10**6, stale_ms=1) == 3
    assert await store.get(_budget_key()) is None


@pytest.mark.asyncio
async def test_a_forced_redrive_keeps_a_live_twins_reservation(fleet) -> None:
    store = PauseStore()
    key = "vr:rev:classify"
    now = 1_000_000
    assert await store.reserve(key, attempt=5, cap=3, per_run=3, now_ms=now, stale_ms=10**9) == 3  # a run newer than the claim
    await store.reset(key, attempt=3)
    assert await store.reserve(key, attempt=6, cap=3, per_run=3, now_ms=now, stale_ms=10**9) == 0


# ---- redrive_unchanged: the same-bytes update's re-dispatch (unforced) -----------------------------------

from app.modules.pipeline.ingress import StageIngress  # noqa: E402


def _ingress_for(h: _Harness, store: PauseStore, registry: StageRegistry | None = None) -> StageIngress:
    coordinator = Coordinator(
        registry or _classify_after_embed(), h.states, h.headlines, h.producer,  # type: ignore[arg-type]
        policy_for=lambda _org: DEFAULT_POLICY, logger=logging.getLogger("test"), clock_ms=h.clock, pause_store=store,
    )
    return StageIngress(coordinator, graph=None, logger=logging.getLogger("test"))  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_redrive_unchanged_keeps_the_pause_budget(fleet) -> None:
    h = _Harness(_classify_after_embed())
    store = PauseStore()
    ingress = _ingress_for(h, store)
    key = stage_state_key(VRID, REV, "classify")
    spent = PauseState(since_ms=h.clock(), charged=3, sends=3)
    await store.put(_budget_key(), spent)
    h.complete("embed")
    h.states.put(
        StageState.from_job(
            StageJob.for_view(_view(), stage="classify", stage_version=1, priority=Priority.BULK, trigger="t", force=False),
            ProgressStatus.PAUSED, h.clock(),
        )
    )

    assert await ingress.redrive_unchanged(VRID, REV) == [f"{key}@1"]

    assert await store.get(_budget_key()) == spent
    [(_topic, _event, payload, _key)] = h.producer.sent
    job = StageJob.model_validate(payload)
    assert job.force is False and job.priority is Priority.BULK


@pytest.mark.asyncio
async def test_redrive_unchanged_without_a_recorded_revision_is_none(fleet) -> None:
    h = _Harness(_classify_after_embed())
    assert await _ingress_for(h, PauseStore()).redrive_unchanged(VRID, REV) is None


@pytest.mark.asyncio
async def test_redrive_unchanged_leaves_finished_and_deferred_stages_alone(fleet) -> None:
    """A finished stage is not claimed (the claim writes the record's headline status and its finish clears `reason`),
    and a stage with no state stays deferred."""
    h = _Harness(_classify_after_embed())
    ingress = _ingress_for(h, PauseStore())
    h.complete("embed")
    h.complete("classify")

    assert await ingress.redrive_unchanged(VRID, REV) == []
    assert h.producer.sent == [] and h.headlines.writes == []

    del h.states.states[stage_state_key(VRID, REV, "classify")]
    assert await ingress.redrive_unchanged(VRID, REV) == []


@pytest.mark.asyncio
async def test_the_claim_itself_refuses_a_stage_that_finished_after_the_snapshot(fleet) -> None:
    """The snapshot said PAUSED; by the claim the stage is COMPLETED. The restricted claim does not queue it again."""
    from app.modules.pipeline.coordinator import _UNFINISHED

    h = _Harness(_classify_after_embed())
    h.complete("embed")
    h.complete("classify")

    assert await h.coordinator.redrive(_view(), "classify", priority=Priority.BULK, force=False, only_from=_UNFINISHED) is None
    assert h.status("classify") is ProgressStatus.COMPLETED
    assert h.producer.sent == [] and h.headlines.writes == []
    # Unrestricted, the same redrive claims it, as before.
    assert await h.coordinator.redrive(_view(), "classify", priority=Priority.BULK, force=False) is not None


@pytest.mark.asyncio
async def test_redrive_unchanged_recovers_an_interrupted_classify_hand_off(fleet) -> None:
    """embed is recorded, classify never got a state, and the record still waits for classification (QUEUED): owed.
    A deferred classification (NOT_STARTED) stays deferred."""
    h = _Harness(_classify_after_embed())
    ingress = _ingress_for(h, PauseStore())
    h.complete("embed")

    assert await ingress.redrive_unchanged(VRID, REV, {"extractionStatus": "NOT_STARTED"}) == []
    assert h.status("classify") is None

    assert await ingress.redrive_unchanged(VRID, REV, {"extractionStatus": "QUEUED"}) == [f"{stage_state_key(VRID, REV, 'classify')}@1"]
    assert h.status("classify") is ProgressStatus.QUEUED


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ProgressStatus.FAILED, ProgressStatus.PAUSED, ProgressStatus.IN_PROGRESS])
async def test_redrive_unchanged_claims_only_a_failed_or_paused_stage(fleet, status: ProgressStatus) -> None:
    h = _Harness(_classify_after_embed())
    ingress = _ingress_for(h, PauseStore())
    h.complete("embed")
    h.states.put(
        StageState.from_job(
            StageJob.for_view(_view(), stage="classify", stage_version=1, priority=Priority.BULK, trigger="t", force=False),
            status, h.clock(),
        )
    )

    dispatched = await ingress.redrive_unchanged(VRID, REV)

    if status is ProgressStatus.IN_PROGRESS:
        assert dispatched == [] and h.producer.sent == []
    else:
        assert dispatched == [f"{stage_state_key(VRID, REV, 'classify')}@1"]


def _classify_and_entities(*, entities_applies: bool = True, classify_applies: bool = True) -> StageRegistry:
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(_stage("classify", "embed", applicable=classify_applies, headline=HeadlineField.EXTRACTION))
    registry.register(_stage("entities", "embed", applicable=entities_applies))
    return registry


@pytest.mark.asyncio
@pytest.mark.parametrize(("applies", "expected"), [(True, ProgressStatus.QUEUED), (False, ProgressStatus.SKIPPED)])
async def test_redrive_unchanged_recovers_entities_lost_after_the_classify_claim(
    fleet, applies: bool, expected: ProgressStatus
) -> None:
    """embed is recorded and classify finished, but the process stopped before entities got a state: the hand-off
    is unfinished whatever the record's extraction status says. It goes through the normal applicability check."""
    registry = _classify_and_entities(entities_applies=applies)
    h = _Harness(registry)
    ingress = _ingress_for(h, PauseStore(), registry)
    h.complete("embed")
    h.complete("classify")

    dispatched = await ingress.redrive_unchanged(VRID, REV, {"extractionStatus": "COMPLETED"})

    assert h.status("entities") is expected
    assert dispatched == ([f"{stage_state_key(VRID, REV, 'entities')}@1"] if applies else [])
    assert h.status("classify") is ProgressStatus.COMPLETED


@pytest.mark.asyncio
async def test_redrive_unchanged_does_not_publish_a_classify_that_does_not_apply(fleet) -> None:
    """The record is QUEUED for classification and the hand-off died before the applicability check (no text, no
    images): the recovery records SKIPPED and publishes nothing, as a finished hand-off would have."""
    registry = _classify_and_entities(classify_applies=False, entities_applies=False)
    h = _Harness(registry)
    ingress = _ingress_for(h, PauseStore(), registry)
    h.complete("embed")

    assert await ingress.redrive_unchanged(VRID, REV, {"extractionStatus": "QUEUED"}) == []

    assert h.status("classify") is ProgressStatus.SKIPPED and h.status("entities") is ProgressStatus.SKIPPED
    assert h.producer.sent == []


@pytest.mark.asyncio
async def test_a_stop_between_the_classify_dispatch_and_the_entities_claim_is_healed_once(fleet) -> None:
    """The hand-off claims successors one by one. The process stopped after classify was dispatched and before entities
    was claimed: a same-bytes update dispatches entities exactly once, and never claims classify again."""
    registry = _classify_and_entities()
    h = _Harness(registry)
    ingress = _ingress_for(h, PauseStore(), registry)
    real_claim = h.coordinator._claim
    claims: list[str] = []

    async def stop_before_entities(job: StageJob, only_from: frozenset[ProgressStatus] | None = None) -> ProgressStatus | None:
        if job.stage == "entities":
            raise RuntimeError("process stopped")
        claims.append(job.stage)
        return await real_claim(job, only_from)

    h.coordinator._claim = stop_before_entities  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="process stopped"):
        await h.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="index")
    assert claims == ["classify"] and h.status("entities") is None
    h.states.put(h.states.states[stage_state_key(VRID, REV, "classify")].model_copy(update={"status": ProgressStatus.COMPLETED}))
    h.producer.sent.clear()

    for _ in range(3):  # idempotent: later same-bytes updates find nothing more to do
        await ingress.redrive_unchanged(VRID, REV, {"extractionStatus": "COMPLETED"})

    assert [t for t, *_ in h.producer.sent] == ["pipeline.entities"]
    assert h.status("classify") is ProgressStatus.COMPLETED


@pytest.mark.asyncio
async def test_a_stage_that_finishes_after_the_snapshot_is_not_requeued(fleet) -> None:
    """The snapshot says PAUSED; the worker finishes the stage before the claim; the claim refuses it."""
    h = _Harness(_classify_after_embed())
    ingress = _ingress_for(h, PauseStore())
    h.complete("embed")
    key = stage_state_key(VRID, REV, "classify")
    h.states.put(
        StageState.from_job(
            StageJob.for_view(_view(), stage="classify", stage_version=1, priority=Priority.BULK, trigger="t", force=False),
            ProgressStatus.PAUSED, h.clock(),
        )
    )
    real = h.states.get_many

    async def stale_snapshot(*a: str, **k: str) -> dict[str, StageState]:
        snap = await real(*a, **k)
        h.states.put(h.states.states[key].model_copy(update={"status": ProgressStatus.COMPLETED}))
        return snap

    h.states.get_many = stale_snapshot  # type: ignore[method-assign,assignment]

    assert await ingress.redrive_unchanged(VRID, REV, {"extractionStatus": "QUEUED"}) == []
    assert h.status("classify") is ProgressStatus.COMPLETED
    assert h.producer.sent == [] and h.headlines.writes == []


@pytest.mark.asyncio
async def test_a_refused_publish_in_the_recovery_stays_queued_and_is_retried_once_per_sweep_pass(fleet) -> None:
    """The recovery creates the missing classify state and the broker refuses the publish. The claim stays QUEUED and
    unpublished (nothing is raised, so nothing books a failure); each sweep pass sends it once, and once it is on the
    broker the next pass sends nothing."""
    h = _Harness(_classify_after_embed(), reject_next=2)
    ingress = _ingress_for(h, PauseStore())
    h.complete("embed")
    key = stage_state_key(VRID, REV, "classify")

    assert await ingress.redrive_unchanged(VRID, REV, {"extractionStatus": "QUEUED"}) == [f"{key}@1"]
    assert h.status("classify") is ProgressStatus.QUEUED and h.producer.sent == []

    h.clock.advance(120_000)
    first = await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)  # refused again
    assert (first.republished, h.producer.sent) == (0, [])
    h.clock.advance(120_000)
    second = await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)
    assert second.republished == 1 and [t for t, *_ in h.producer.sent] == ["pipeline.classify"]
    third = await h.coordinator.sweep(queued_older_than_ms=60_000, limit=10)
    assert third.republished == 0 and len(h.producer.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ProgressStatus.COMPLETED, ProgressStatus.SKIPPED])
async def test_a_missing_stage_that_finishes_after_the_snapshot_is_not_requeued(fleet, status: ProgressStatus) -> None:
    """The snapshot shows entities missing; the interrupted hand-off's own job creates and finishes it before the
    recovery's claim, which therefore must not queue it again."""
    registry = _classify_and_entities()
    h = _Harness(registry)
    ingress = _ingress_for(h, PauseStore(), registry)
    h.complete("embed")
    h.complete("classify")
    real = h.states.get_many
    calls = 0

    async def stale_snapshot(*a: str, **k: str) -> dict[str, StageState]:
        nonlocal calls
        snap = await real(*a, **k)
        calls += 1
        if calls == 1:
            job = StageJob.for_view(_view(), stage="entities", stage_version=1, priority=Priority.BULK, trigger="t", force=False)
            h.states.put(StageState.from_job(job, status, h.clock()))
        return snap

    h.states.get_many = stale_snapshot  # type: ignore[method-assign,assignment]

    assert await ingress.redrive_unchanged(VRID, REV, {"extractionStatus": "COMPLETED"}) == []
    assert h.status("entities") is status and h.producer.sent == []


@pytest.mark.asyncio
async def test_a_stage_behind_a_missing_prerequisite_waits_for_it(fleet) -> None:
    """A stage that requires classify is not dispatched while classify is deferred: the last prerequisite to finish
    dispatches it."""
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(_stage("classify", "embed", headline=HeadlineField.EXTRACTION))
    registry.register(_stage("after-classify", "classify"))
    h = _Harness(registry)
    ingress = _ingress_for(h, PauseStore(), registry)
    h.complete("embed")

    assert await ingress.redrive_unchanged(VRID, REV, {"extractionStatus": "NOT_STARTED"}) == []
    assert h.status("classify") is None and h.status("after-classify") is None
    assert h.producer.sent == []


def _registry_with_entities_that_runs_when_off() -> StageRegistry:
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(_stage("classify", "embed", applicable=False, headline=HeadlineField.EXTRACTION))
    entities = _stage("entities", "embed", applicable=False)
    entities.runs_when_not_applicable = True
    registry.register(entities)
    return registry


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [ProgressStatus.FAILED, ProgressStatus.PAUSED, ProgressStatus.NOT_STARTED])
async def test_an_unfinished_stage_that_no_longer_applies_ends_skipped_and_is_not_claimed(fleet, status: ProgressStatus) -> None:
    """Classification turned off after its job failed or paused: the redrive records SKIPPED and spends nothing. The
    entities stage is the exception (it must run to clear what it wrote), so it is still claimed."""
    registry = _registry_with_entities_that_runs_when_off()
    h = _Harness(registry)
    ingress = _ingress_for(h, PauseStore(), registry)
    h.complete("embed")
    for stage in ("classify", "entities"):
        job = StageJob.for_view(_view(), stage=stage, stage_version=1, priority=Priority.BULK, trigger="t", force=False)
        kept = {"paused_output": "{}", "paused_fingerprint": "fp"}
        h.states.put(StageState.from_job(job, status, h.clock()).model_copy(update=kept))

    dispatched = await ingress.redrive_unchanged(VRID, REV, {"extractionStatus": "COMPLETED"})

    assert h.status("classify") is ProgressStatus.SKIPPED
    skipped = h.states.states[stage_state_key(VRID, REV, "classify")]
    assert (skipped.paused_output, skipped.paused_fingerprint) == (None, None), "a skip drops what a pause kept"
    assert dispatched == [f"{stage_state_key(VRID, REV, 'entities')}@1"]
    assert [t for t, *_ in h.producer.sent] == ["pipeline.entities"]
    assert h.headlines.writes and h.headlines.writes[-1][2] is ProgressStatus.SKIPPED
