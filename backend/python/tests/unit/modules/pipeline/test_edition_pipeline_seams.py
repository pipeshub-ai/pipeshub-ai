"""Stages added through ``edition_services.extra_pipeline_stages`` (``app.modules.pipeline.stage_spec``).

- Without added stages the runtime is the built-in one: same stages, topics and limits.
- An added stage is registered after the built-in ones, gets its own IO and limit, and a stage with no limit is
  refused when it is registered, naming the stage, rather than as a KeyError when its consumer starts.
- A stage off for an org (``enabled_for``) writes no stage state and publishes no job for that org on any path:
  dispatch after a prerequisite, redrive, redrive of a revision, the sweep, and a job already queued. The sweep
  keeps a state left from before the turn-off in its status and only restamps it, so it never holds newer jobs out.
"""
from __future__ import annotations

import logging
from typing import ClassVar
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import edition_services
from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.coordinator import Coordinator
from app.modules.pipeline.models import (
    HeadlineField,
    Priority,
    RecordView,
    StageJob,
    StageState,
    Workload,
)
from app.modules.pipeline.policy import DEFAULT_POLICY, PipelinePolicy
from app.modules.pipeline.registry import StageRegistry
from app.modules.pipeline.runtime import build_pipeline_runtime, register_extra_stages
from app.modules.pipeline.stage_spec import StageResources, StageSpec, enabled_check
from app.modules.pipeline.worker import StageJobHandler
from app.services.messaging.config import StreamMessage
from app.services.messaging.consumer_concurrency import StageAdmission
from tests.support.stage_worker_harness import make_job
from tests.unit.modules.pipeline.fakes import (
    Clock,
    InMemoryStageStateStore,
    RecordingHeadlines,
    RecordingProducer,
)
from tests.unit.modules.pipeline.test_coordinator import _view as coordinator_view

ON, OFF = "org-on", "org-off"
VRID, REV = "vr-1", "rev-a"


class _Added:
    name: ClassVar[str] = "added"
    version: ClassVar[int] = 1
    requires: ClassVar[frozenset[str]] = frozenset({"embed"})
    workload: ClassVar[Workload] = Workload.LLM
    headline: ClassVar[HeadlineField | None] = None
    budget_s: ClassVar[float] = 30.0

    def applies(self, view: RecordView, policy: PipelinePolicy) -> bool:
        return False  # would write SKIPPED, if anything were written


class _After:
    """A stage after the added one, on for every org."""

    name: ClassVar[str] = "after"
    version: ClassVar[int] = 1
    requires: ClassVar[frozenset[str]] = frozenset({"added"})
    workload: ClassVar[Workload] = Workload.LLM
    headline: ClassVar[HeadlineField | None] = None
    budget_s: ClassVar[float] = 30.0

    def applies(self, view: RecordView, policy: PipelinePolicy) -> bool:
        return True


def _io(job, deadline, resources):  # noqa: ANN202
    return ("added-io", job.stage, resources)


def _spec(enabled_for=lambda org: org == ON, limit: int = 2) -> StageSpec:
    return StageSpec(stage=_Added(), io_factory=_io, concurrency_limit=limit, enabled_for=enabled_for)


def _runtime(extra: tuple[StageSpec, ...] | None = None):  # noqa: ANN202
    sink = MagicMock()
    sink.blob_storage = AsyncMock()
    return build_pipeline_runtime(
        logger=logging.getLogger("t"), config_service=AsyncMock(), graph=AsyncMock(), sink=sink,
        document_extraction=AsyncMock(), extraction_client=None, record_from_document=MagicMock(),
        extra_stages=extra,
    )


def _view(org: str) -> RecordView:
    return coordinator_view(org_id=org, virtual_record_id=VRID, rev=REV)


def _job(org: str, stage: str = "added") -> StageJob:
    return make_job(stage=stage, org_id=org, virtual_record_id=VRID, rev=REV)


class _World:
    def __init__(self, spec: StageSpec, *more: StageSpec) -> None:
        self.clock = Clock()
        self.states = InMemoryStageStateStore(self.clock)
        self.headlines = RecordingHeadlines()
        self.producer = RecordingProducer()
        self.registry = StageRegistry()
        self.registry.register_external("embed")
        limits: dict[str, int] = {}
        self.enabled = enabled_check(register_extra_stages(self.registry, limits, (spec, *more)), logging.getLogger("t"))
        self.coordinator = Coordinator(
            self.registry, self.states, self.headlines, self.producer,  # type: ignore[arg-type]
            policy_for=lambda _org: DEFAULT_POLICY, logger=logging.getLogger("t"), clock_ms=self.clock,
            stage_enabled=self.enabled,
        )
        self.io_calls: list[str] = []

        def io_for(job, deadline):  # noqa: ANN202
            self.io_calls.append(job.org_id)
            raise AssertionError("a job of a stage that is off must not build its IO")

        self.handler = StageJobHandler(
            self.registry, self.states, self.headlines, self.coordinator, io_for,
            logger=logging.getLogger("t"), worker_id="w1", clock_ms=self.clock, stage_enabled=self.enabled,
        )

    def writes(self) -> dict[str, object]:
        return {key: state.status for key, state in self.states.states.items() if not key.endswith(":embed")}


class TestDefault:
    def test_the_default_adds_no_stage(self) -> None:
        assert tuple(edition_services.extra_pipeline_stages()) == ()

    def test_without_added_stages_the_runtime_is_the_built_in_one(self) -> None:
        runtime = _runtime()
        assert runtime.registry.names() == ("classify", "entities")
        assert set(runtime.stage_limits) == {"classify", "entities"}
        assert set(runtime.stats()["stages"]) == {"classify", "entities"}


class TestRegistration:
    def test_an_added_stage_runs_after_the_built_in_ones_with_its_own_limit_and_io(self) -> None:
        runtime = _runtime((_spec(limit=3),))
        assert runtime.registry.names() == ("classify", "entities", "added")
        assert runtime.registry.topic_for("added") == "pipeline.added"
        assert runtime.stage_limits["added"] == 3
        assert runtime.stats()["stages"]["added"]["limit"] == 3
        io = runtime.handler._io_for(_job(ON), MagicMock())
        assert io[:2] == ("added-io", "added") and isinstance(io[2], StageResources)

    @pytest.mark.parametrize("limit", [0, -1, None, True, 1.5])
    def test_a_stage_without_a_usable_limit_is_refused_by_name(self, limit: object) -> None:
        with pytest.raises(ValueError, match="'added' needs a concurrency_limit"):
            _spec(limit=limit)  # type: ignore[arg-type]

    def test_a_registered_stage_without_a_limit_fails_at_registration_not_at_consumer_start(self) -> None:
        registry = StageRegistry()
        registry.register_external("embed")
        registry.register(_Added())
        with pytest.raises(ValueError, match=r"\['added'\] have no concurrency limit"):
            register_extra_stages(registry, {}, ())

    @pytest.mark.parametrize("headline", list(HeadlineField))
    def test_a_stage_that_writes_a_record_field_is_refused_by_name(self, headline: HeadlineField) -> None:
        class _Writes(_Added):
            pass

        _Writes.headline = headline
        spec = StageSpec(stage=_Writes(), io_factory=_io, concurrency_limit=1)
        registry = StageRegistry()
        registry.register_external("embed")
        with pytest.raises(ValueError, match=f"'added' may not write the record field '{headline.value}'"):
            register_extra_stages(registry, {}, (spec,))
        assert not registry.has("added")

    def test_only_stage_specs_are_accepted(self) -> None:
        registry = StageRegistry()
        registry.register_external("embed")
        with pytest.raises(TypeError, match="StageSpec"):
            register_extra_stages(registry, {}, (_Added(),))  # type: ignore[arg-type]

    def test_the_workload_is_the_stages(self) -> None:
        assert _spec().workload is Workload.LLM


class _WideWindow:
    """A model window wider than the added stage's limit."""

    mode = "on"
    cap = 16

    async def widest(self) -> int:
        return 8


class TestModelWindow:
    async def test_an_added_stage_keeps_its_limit_when_the_model_window_is_wider(self) -> None:
        runtime = _runtime((_spec(limit=1),))
        slots = runtime.window_stage_slots(_WideWindow())  # type: ignore[arg-type]
        for slot in slots.values():
            await slot.refresh()
        assert set(slots) == {"classify", "entities"}
        assert slots["classify"]() == 8
        added = StageAdmission(
            stage="added", limit=runtime.stage_limits["added"], workers=2, live_limit=slots.get("added"),
        )
        assert added.permits == 1
        assert added.lease_limit == 2

    def test_without_added_stages_every_built_in_stage_follows_the_window(self) -> None:
        assert set(_runtime().window_stage_slots(_WideWindow())) == {"classify", "entities"}  # type: ignore[arg-type]


class TestOffForAnOrg:
    @pytest.mark.asyncio
    async def test_dispatch_after_the_prerequisite_writes_and_publishes_nothing(self) -> None:
        world = _World(_spec())
        assert await world.coordinator.on_external_done("embed", _view(OFF), priority=Priority.BULK, trigger="t") == []
        assert world.writes() == {} and world.producer.sent == []

    @pytest.mark.asyncio
    async def test_an_org_it_is_on_for_is_evaluated_as_usual(self) -> None:
        """Control: the stage does not apply, so it is recorded SKIPPED (a state write) for the org it is on for."""
        world = _World(_spec())
        await world.coordinator.on_external_done("embed", _view(ON), priority=Priority.BULK, trigger="t")
        assert world.writes() == {f"{VRID}:{REV}:added": ProgressStatus.SKIPPED}

    @pytest.mark.asyncio
    async def test_a_stage_turned_off_while_its_prerequisites_are_read_is_not_recorded_for_the_org(self) -> None:
        on = {"value": True}
        world = _World(_spec(enabled_for=lambda org: on["value"]))
        read = world.states.get_many

        async def turned_off_while_reading(virtual_record_id: str, rev: str) -> dict[str, StageState]:
            on["value"] = False
            return await read(virtual_record_id, rev)

        world.states.get_many = turned_off_while_reading  # type: ignore[method-assign]
        world.states.put(StageState.from_job(_job(ON, "embed"), ProgressStatus.COMPLETED, world.clock()))
        assert await world.coordinator.on_external_done("embed", _view(ON), priority=Priority.BULK, trigger="t") == []
        assert world.writes() == {} and world.producer.sent == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("finished", [ProgressStatus.COMPLETED, ProgressStatus.SKIPPED])
    async def test_a_stage_after_it_that_its_finished_state_satisfies_is_dispatched(self, finished: ProgressStatus) -> None:
        """Turned off after it finished for the revision, the stage is not run again, but what it finished still lets
        the stage after it run, as it would have when it finished."""
        world = _World(_spec(), StageSpec(stage=_After(), io_factory=_io, concurrency_limit=1))
        world.states.put(StageState.from_job(_job(OFF, "embed"), ProgressStatus.COMPLETED, world.clock()))
        world.states.put(StageState.from_job(_job(OFF, "added"), finished, world.clock()))
        published = await world.coordinator.on_external_done("embed", _view(OFF), priority=Priority.BULK, trigger="t")
        assert [job["stage"] for job in world.producer.jobs()] == ["after"], published
        assert world.writes()[f"{VRID}:{REV}:added"] is finished

    @pytest.mark.asyncio
    async def test_a_stage_after_it_waits_while_it_has_not_finished(self) -> None:
        world = _World(_spec(), StageSpec(stage=_After(), io_factory=_io, concurrency_limit=1))
        assert await world.coordinator.on_external_done("embed", _view(OFF), priority=Priority.BULK, trigger="t") == []
        assert world.producer.sent == []

    @pytest.mark.asyncio
    async def test_redrive_and_redrive_revision_write_nothing(self) -> None:
        world = _World(_spec())
        assert await world.coordinator.redrive(_view(OFF), "added", priority=Priority.BULK, force=True) is None
        world.states.put(StageState.from_job(_job(OFF, "embed"), ProgressStatus.COMPLETED, world.clock()))
        dispatched = await world.coordinator.redrive_revision(
            VRID, REV, ["added"], priority=Priority.BULK, force=True, only_unfinished=True, recover_missing=True,
        )
        assert dispatched == []
        assert world.writes() == {} and world.producer.sent == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [ProgressStatus.QUEUED, ProgressStatus.PAUSED, ProgressStatus.IN_PROGRESS])
    async def test_the_sweep_leaves_its_states_alone(self, status: ProgressStatus) -> None:
        world = _World(_spec())
        world.states.put(StageState.from_job(_job(OFF), status, world.clock()))
        world.clock.advance(10_000_000)
        report = await world.coordinator.sweep(
            queued_older_than_ms=1, limit=10, republish_after_ms=1, in_progress_older_than_ms=1,
        )
        assert (report.republished, report.reclaimed) == (0, 0)
        assert world.writes() == {f"{VRID}:{REV}:added": status} and world.producer.sent == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [ProgressStatus.QUEUED, ProgressStatus.PAUSED, ProgressStatus.IN_PROGRESS])
    async def test_its_older_states_never_hold_an_org_it_is_on_for_out_of_the_sweep(
        self, status: ProgressStatus
    ) -> None:
        """More states of an org it is off for than the sweep reads at once, all older than one of an org it is on
        for: each pass moves the ones it read behind the rest, so the next pass reaches the on org's job."""
        world = _World(_spec())
        for n in range(3):
            world.states.put(StageState.from_job(
                make_job(stage="added", org_id=OFF, virtual_record_id=f"off-{n}", rev=REV), status, world.clock()
            ))
            world.clock.advance(1)
        on_job = make_job(stage="added", org_id=ON, virtual_record_id="on-1", rev=REV)
        world.states.put(StageState.from_job(on_job, status, world.clock()))
        world.clock.advance(10_000_000)

        for _ in range(4):
            await world.coordinator.sweep(
                queued_older_than_ms=1, limit=2, republish_after_ms=1, in_progress_older_than_ms=1,
            )
            world.clock.advance(1)

        assert {job["virtualRecordId"] for job in world.producer.jobs()} == {"on-1"}
        assert {k: v for k, v in world.writes().items() if k.startswith("off-")} == {
            f"off-{n}:{REV}:added": status for n in range(3)
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [ProgressStatus.QUEUED, ProgressStatus.PAUSED])
    async def test_a_held_org_s_states_keep_their_status_while_the_stage_is_off(
        self, status: ProgressStatus, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A hold requeues a held job's state for the first pass after it; a stage that is off must not be requeued."""
        import app.modules.pipeline.coordinator as coordinator_module

        monkeypatch.setattr(coordinator_module, "work_held", AsyncMock(return_value=True))
        world = _World(_spec())
        world.states.put(StageState.from_job(_job(OFF), status, world.clock()))
        world.clock.advance(10_000_000)
        await world.coordinator.sweep(queued_older_than_ms=1, limit=10, republish_after_ms=1)
        assert world.writes() == {f"{VRID}:{REV}:added": status} and world.producer.sent == []

    @pytest.mark.asyncio
    async def test_a_state_the_sweep_moved_back_is_republished_once_the_stage_is_turned_on(self) -> None:
        on = {"value": False}
        world = _World(_spec(enabled_for=lambda org: on["value"]))
        world.states.put(StageState.from_job(_job(ON), ProgressStatus.QUEUED, world.clock()))
        world.clock.advance(10_000_000)
        await world.coordinator.sweep(queued_older_than_ms=100, limit=10, republish_after_ms=1)
        on["value"] = True
        world.clock.advance(101)
        report = await world.coordinator.sweep(queued_older_than_ms=100, limit=10, republish_after_ms=1)
        assert report.republished == 1 and [job["orgId"] for job in world.producer.jobs()] == [ON]

    @pytest.mark.asyncio
    async def test_a_failed_job_a_provider_hold_owes_stays_owed_until_the_stage_is_turned_on(self) -> None:
        on = {"value": False}
        world = _World(_spec(enabled_for=lambda org: on["value"]))
        world.states.put(StageState.from_job(_job(ON), ProgressStatus.FAILED, world.clock()))
        key = f"{VRID}:{REV}:added"
        pause = MagicMock(available=True)
        pause.reconcile_owed = AsyncMock()
        pause.new_epoch = AsyncMock()
        pause.pending_redrives = AsyncMock(return_value={"scope": [(key, "")]})
        pause.redrive_done = AsyncMock()
        world.handler._pause = pause

        assert await world.handler.retry_hold_redrives() == 0
        pause.redrive_done.assert_not_awaited()
        assert world.writes() == {key: ProgressStatus.FAILED} and world.producer.sent == []

        on["value"] = True
        assert await world.handler.retry_hold_redrives() == 1
        pause.redrive_done.assert_awaited_once_with("scope", key)
        assert world.writes()[key] is not ProgressStatus.FAILED

    @pytest.mark.asyncio
    async def test_a_stage_turned_off_while_its_owed_redrive_is_prepared_keeps_the_job_owed(self) -> None:
        on = {"value": True}
        world = _World(_spec(enabled_for=lambda org: on["value"]))
        world.states.put(StageState.from_job(_job(ON), ProgressStatus.FAILED, world.clock()))
        key = f"{VRID}:{REV}:added"
        pause = MagicMock(available=True)
        pause.reconcile_owed = AsyncMock()

        async def turned_off(*_: object) -> None:
            on["value"] = False

        pause.new_epoch = AsyncMock(side_effect=turned_off)
        pause.pending_redrives = AsyncMock(return_value={"scope": [(key, "")]})
        pause.redrive_done = AsyncMock()
        world.handler._pause = pause

        assert await world.handler.retry_hold_redrives() == 0
        pause.redrive_done.assert_not_awaited()
        assert world.writes() == {key: ProgressStatus.FAILED} and world.producer.sent == []

    @pytest.mark.asyncio
    async def test_a_job_already_queued_is_dropped_without_a_read_or_write(self) -> None:
        world = _World(_spec())
        world.states.put(StageState.from_job(_job(OFF), ProgressStatus.QUEUED, world.clock()))
        before = dict(world.states.states)
        message = StreamMessage(eventType="stageJob", payload=_job(OFF).model_dump(mode="json", by_alias=True))
        _ = [e async for e in world.handler(message)]
        assert world.io_calls == [] and world.states.states == before
        assert world.handler.outcomes("added")["skipped"] == 1

    @pytest.mark.asyncio
    async def test_a_job_already_running_when_it_is_turned_off_finishes_and_keeps_its_state(self) -> None:
        """Turning a stage off does not throw away work already under way: the job records what it finished, and a
        later turn-on reads that state as any finished stage's."""
        from app.modules.pipeline.models import (
            StageFingerprint,
            StageOutcome,
            StageResult,
        )
        from tests.unit.modules.pipeline.fakes import StubIO

        on = {"value": True}

        class _TurnedOffWhileRunning(_Added):
            def applies(self, view: RecordView, policy: PipelinePolicy) -> bool:
                return True

            async def fingerprint(self, job: StageJob, io: object) -> StageFingerprint:
                return StageFingerprint(stage=self.name, stage_version=self.version, input_digest=job.text_digest,
                                        config_digest="c")

            async def run(self, job: StageJob, io: object) -> StageResult:
                on["value"] = False
                return StageResult(outcome=StageOutcome.COMPLETED)

        world = _World(StageSpec(stage=_TurnedOffWhileRunning(), io_factory=_io, concurrency_limit=1,
                                 enabled_for=lambda _org: on["value"]))
        world.handler._io_for = StubIO
        world.states.put(StageState.from_job(_job(ON), ProgressStatus.QUEUED, world.clock()))
        message = StreamMessage(eventType="stageJob", payload=_job(ON).model_dump(mode="json", by_alias=True))
        _ = [e async for e in world.handler(message)]
        assert not on["value"]
        assert world.writes() == {f"{VRID}:{REV}:added": ProgressStatus.COMPLETED}

    @pytest.mark.asyncio
    async def test_a_predicate_that_raises_counts_as_off(self) -> None:
        def broken(_org: str) -> bool:
            raise RuntimeError("snapshot unavailable")

        world = _World(_spec(enabled_for=broken))
        assert await world.coordinator.on_external_done("embed", _view(ON), priority=Priority.BULK, trigger="t") == []
        assert world.writes() == {} and world.producer.sent == []

    def test_built_in_stages_are_always_on(self) -> None:
        enabled = enabled_check({"added": _spec(enabled_for=lambda _org: False)}, logging.getLogger("t"))
        assert enabled("classify", OFF) and not enabled("added", OFF)

    @pytest.mark.parametrize("answer", [1, "yes", [0], object(), None, 0])
    def test_a_predicate_that_answers_something_other_than_true_counts_as_off(self, answer: object) -> None:
        enabled = enabled_check({"added": _spec(enabled_for=lambda _org: answer)}, logging.getLogger("t"))  # type: ignore[arg-type,return-value]
        assert not enabled("added", ON)

    def test_a_predicate_that_answers_with_something_to_await_counts_as_off(self) -> None:
        """An ``async`` predicate returns a coroutine, which is truthy: it is not an answer, and the stage stays off."""

        class _Awaitable:
            def __await__(self):  # noqa: ANN204
                yield from ()
                return True

        enabled = enabled_check({"added": _spec(enabled_for=lambda _org: _Awaitable())}, logging.getLogger("t"))  # type: ignore[arg-type,return-value]
        assert not enabled("added", ON)

    def test_a_predicate_that_answers_true_turns_the_stage_on(self) -> None:
        enabled = enabled_check({"added": _spec(enabled_for=lambda org: org == ON)}, logging.getLogger("t"))
        assert enabled("added", ON) and not enabled("added", OFF)
