"""Stages added through ``edition_services.extra_pipeline_stages`` (``app.modules.pipeline.stage_spec``).

- Without added stages the runtime is the built-in one: same stages, topics and limits.
- An added stage is registered after the built-in ones, gets its own IO and limit, and a stage with no limit is
  refused when it is registered, naming the stage, rather than as a KeyError when its consumer starts.
- A stage off for an org (``enabled_for``) writes no stage state and publishes no job for that org on any path:
  dispatch after a prerequisite, redrive, redrive of a revision, the sweep, and a job already queued.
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
    def __init__(self, spec: StageSpec) -> None:
        self.clock = Clock()
        self.states = InMemoryStageStateStore(self.clock)
        self.headlines = RecordingHeadlines()
        self.producer = RecordingProducer()
        self.registry = StageRegistry()
        self.registry.register_external("embed")
        limits: dict[str, int] = {}
        self.enabled = enabled_check(register_extra_stages(self.registry, limits, (spec,)), logging.getLogger("t"))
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

    def test_only_stage_specs_are_accepted(self) -> None:
        registry = StageRegistry()
        registry.register_external("embed")
        with pytest.raises(TypeError, match="StageSpec"):
            register_extra_stages(registry, {}, (_Added(),))  # type: ignore[arg-type]

    def test_the_workload_is_the_stages(self) -> None:
        assert _spec().workload is Workload.LLM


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
