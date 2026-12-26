"""Stage dispatch under an AI mode: a stage the mode turns off ends SKIPPED with the mode's reason, is never published,
and keeps what an earlier run wrote. Cloud dispatch is unchanged (golden)."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline import ai_mode
from app.modules.pipeline.ai_mode import CLASSIFY, NER
from app.modules.pipeline.coordinator import (
    Coordinator,
    FollowerRedrive,
    Representative,
)
from app.modules.pipeline.models import (
    HeadlineField,
    Priority,
    RecordView,
    StageJob,
    StageState,
    stage_state_key,
)
from app.modules.pipeline.policy import NOT_APPLICABLE, parse_ai_mode_reason
from app.modules.pipeline.registry import StageRegistry
from app.modules.pipeline.stages.classify import ClassifyStage
from app.modules.pipeline.stages.entities import EntitiesStage
from app.services.resource_governor.models import ParseTier
from tests.unit.modules.pipeline.ai_mode_support import FakeAiConfig, use_gate
from tests.unit.modules.pipeline.fakes import (
    Clock,
    InMemoryStageStateStore,
    RecordingHeadlines,
    RecordingProducer,
)

VRID, REV, ORG = "vr-1", "rev-a", "org-1"



def _view(**overrides: object) -> RecordView:
    fields: dict[str, object] = {
        "org_id": ORG, "virtual_record_id": VRID, "rev": REV, "record_ids": ("rec-1",), "connector_id": "conn-1",
        "tier": ParseTier.LIGHT, "text_digest": "t", "blocks_digest": "b", "text_chars": 10, "has_tables": False,
        "has_images": False,
    }
    fields.update(overrides)
    return RecordView.model_validate(fields)


class _World:
    def __init__(self, mode: str | None) -> None:
        gate = use_gate(FakeAiConfig(mode))
        registry = StageRegistry()
        registry.register_external("embed")
        registry.register(ClassifyStage())
        registry.register(EntitiesStage())
        self.clock = Clock()
        self.states = InMemoryStageStateStore(self.clock)
        self.headlines = RecordingHeadlines()
        self.producer = RecordingProducer()
        self.coordinator = Coordinator(
            registry, self.states, self.headlines, self.producer,  # type: ignore[arg-type]
            policy_for=gate.dispatch_policy, logger=logging.getLogger("test"), clock_ms=self.clock,
        )

    def state(self, stage: str) -> StageState | None:
        return self.states.states.get(stage_state_key(VRID, REV, stage))


async def test_cpu_skips_llm_stages_with_the_mode_reason() -> None:
    world = _World("cpu")
    published = await world.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="index")
    assert published == []
    assert world.producer.sent == []
    for stage, step in (("classify", CLASSIFY), ("entities", NER)):
        state = world.state(stage)
        assert state is not None and state.status is ProgressStatus.SKIPPED
        assert parse_ai_mode_reason(state.reason) == (step,)
    [(_, field, status, _, reason)] = world.headlines.writes
    assert (field, status) == (HeadlineField.EXTRACTION, ProgressStatus.SKIPPED)
    assert parse_ai_mode_reason(reason) == (CLASSIFY,)


@pytest.mark.parametrize("mode", [None, "cloud"])
async def test_cloud_dispatch_is_unchanged(mode: str | None) -> None:
    world = _World(mode)
    published = await world.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="index")
    assert sorted(published) == [f"{VRID}:{REV}:classify@1", f"{VRID}:{REV}:entities@1"]
    assert world.state("classify").status is ProgressStatus.QUEUED  # type: ignore[union-attr]
    assert world.state("embed").reason is None  # type: ignore[union-attr]


async def test_a_record_with_no_text_is_still_skipped_as_not_applicable_in_cloud() -> None:
    world = _World("cloud")
    await world.coordinator.on_external_done(
        "embed", _view(text_chars=0), priority=Priority.BULK, trigger="index"
    )
    assert world.state("classify").reason == NOT_APPLICABLE  # type: ignore[union-attr]


async def test_gpu_small_runs_classify_and_skips_entities() -> None:
    world = _World("gpu_small")
    published = await world.coordinator.on_external_done("embed", _view(), priority=Priority.BULK, trigger="index")
    assert published == [f"{VRID}:{REV}:classify@1"]
    assert parse_ai_mode_reason(world.state("entities").reason) == (NER,)  # type: ignore[union-attr]


async def test_redrive_under_cpu_skips_entities_instead_of_clearing() -> None:
    """``entities`` normally runs on a redrive even where it does not apply, to clear the entities of an install that
    turned extraction off. A mode is not that: the stage ends SKIPPED, nothing runs, the entities stay."""
    world = _World("cpu")
    job = StageJob.for_view(_view(), stage="embed", stage_version=1, priority=Priority.BULK, trigger="t", force=False)
    world.states.put(StageState.from_job(job, ProgressStatus.COMPLETED, world.clock()))
    for stage in ("classify", "entities"):
        failed = StageJob.for_view(_view(), stage=stage, stage_version=1, priority=Priority.BULK, trigger="t", force=False)
        world.states.put(StageState.from_job(failed, ProgressStatus.FAILED, world.clock(), reason="model down"))
    dispatched = await world.coordinator.redrive_revision(
        VRID, REV, ["classify", "entities"], priority=Priority.BULK, force=False, only_unfinished=True,
    )
    assert dispatched == []
    assert world.producer.sent == []
    assert parse_ai_mode_reason(world.state("entities").reason) == (NER,)  # type: ignore[union-attr]
    assert world.state("entities").status is ProgressStatus.SKIPPED  # type: ignore[union-attr]
    assert world.state("classify").status is ProgressStatus.SKIPPED  # type: ignore[union-attr]
    # A terminal outcome for the stages copies follow: the obligation is on the row, so the follower sweep settles
    # the copies (a copy the sweep already handed to this stage would otherwise wait for good).
    assert world.state("classify").followers_due and world.state("entities").followers_due  # type: ignore[union-attr]


async def test_embed_state_names_the_skipped_parse_steps() -> None:
    world = _World("cpu")
    await world.coordinator.on_external_done(
        "embed", _view(has_images=True, has_tables=True), priority=Priority.BULK, trigger="index",
        reason=ai_mode.ai_mode_reason(["image_description", "table_llm"]),
    )
    assert parse_ai_mode_reason(world.state("embed").reason) == ("image_description", "table_llm")  # type: ignore[union-attr]


def _ingress_record(*, images: bool, tables: bool) -> Any:  # noqa: ANN401
    from unittest.mock import MagicMock

    from app.config.constants.arangodb import Connectors
    from app.models.blocks import (
        Block,
        BlockGroup,
        BlocksContainer,
        BlockType,
        DataFormat,
        GroupType,
    )

    record = MagicMock()
    record.id, record.org_id, record.virtual_record_id = "rec-1", ORG, VRID
    record.connector_id, record.connector_name = "conn-1", Connectors.KNOWLEDGE_BASE
    record.mime_type, record.extension = "text/plain", "txt"
    blocks = [Block(index=0, type=BlockType.TEXT, format=DataFormat.TXT, data="hello")]
    if images:
        blocks.append(Block(index=1, type=BlockType.IMAGE, format=DataFormat.BASE64, data={"uri": "data:image/png;base64,AA"}))
    groups = [BlockGroup(index=0, type=GroupType.TABLE, data={})] if tables else []
    record.block_containers = BlocksContainer(blocks=blocks, block_groups=groups)
    return record


def _ingress() -> tuple[Any, Any]:
    from unittest.mock import AsyncMock, MagicMock

    from app.modules.pipeline.ingress import StageIngress

    coordinator, graph = AsyncMock(), AsyncMock()
    coordinator.on_external_done = AsyncMock(return_value=[])
    graph.get_document = AsyncMock(return_value={"contentRev": REV})
    return StageIngress(coordinator, graph, MagicMock()), coordinator


async def test_ingress_names_the_skipped_parse_steps_on_the_embed_state() -> None:
    use_gate(FakeAiConfig("cpu"))
    ingress, coordinator = _ingress()
    await ingress.on_indexed(_ingress_record(images=True, tables=True), trigger="newRecord")
    reason = coordinator.on_external_done.await_args.kwargs["reason"]
    assert parse_ai_mode_reason(reason) == ("image_description", "table_llm")


async def test_ingress_names_nothing_when_nothing_was_skipped() -> None:
    use_gate(FakeAiConfig("cpu"))
    ingress, coordinator = _ingress()
    await ingress.on_indexed(_ingress_record(images=False, tables=False), trigger="newRecord")
    assert "reason" not in coordinator.on_external_done.await_args.kwargs


@pytest.mark.parametrize("mode", [None, "cloud"])
async def test_ingress_cloud_hand_off_is_unchanged(mode: str | None) -> None:
    use_gate(FakeAiConfig(mode))
    ingress, coordinator = _ingress()
    await ingress.on_indexed(_ingress_record(images=True, tables=True), trigger="newRecord")
    assert "reason" not in coordinator.on_external_done.await_args.kwargs


async def test_ingress_hand_off_survives_an_unreadable_mode() -> None:
    config = FakeAiConfig(None)
    config.fail = ConnectionError("store down")
    use_gate(config)
    ingress, coordinator = _ingress()
    await ingress.on_indexed(_ingress_record(images=True, tables=True), trigger="newRecord")
    coordinator.on_external_done.assert_awaited_once()
    assert "reason" not in coordinator.on_external_done.await_args.kwargs


@pytest.mark.parametrize(
    ("mode", "text_chars", "outcome", "status", "reason"),
    [
        ("cloud", 10, FollowerRedrive.CLAIMED, ProgressStatus.QUEUED, None),
        ("cloud", 0, FollowerRedrive.SKIPPED, ProgressStatus.SKIPPED, NOT_APPLICABLE),
        ("cpu", 10, FollowerRedrive.SKIPPED, ProgressStatus.SKIPPED, (CLASSIFY,)),
    ],
)
async def test_a_stage_run_again_for_copies_waits_for_the_orgs_mode(
    mode: str, text_chars: int, outcome: FollowerRedrive, status: ProgressStatus, reason: str | tuple[str, ...] | None
) -> None:
    """The gate's policy is read asynchronously; a skip names the mode, so a later re-run of skipped steps finds it."""
    world = _World(mode)
    job = StageJob.for_view(
        _view(text_chars=text_chars), stage="embed", stage_version=1, priority=Priority.BULK, trigger="t", force=False
    )
    world.states.put(StageState.from_job(job, ProgressStatus.COMPLETED, world.clock()))
    assert await world.coordinator.redrive_for_followers(
        VRID, REV, "classify", Representative(record_id="copy-1", connector_id="conn-1"), org_id=ORG
    ) is outcome
    state = world.state("classify")
    assert state is not None and state.status is status
    assert (parse_ai_mode_reason(state.reason) if isinstance(reason, tuple) else state.reason) == reason


@pytest.mark.parametrize("seen", [None, ProgressStatus.NOT_STARTED])
async def test_a_skip_another_dispatch_wrote_first_is_not_reported_as_this_calls(seen: ProgressStatus | None) -> None:
    """The dispatch's own skip names no copies to settle, so the caller must keep the copies' next visit."""
    world = _World("cpu")
    job = StageJob.for_view(_view(), stage="embed", stage_version=1, priority=Priority.BULK, trigger="t", force=False)
    world.states.put(StageState.from_job(job, ProgressStatus.COMPLETED, world.clock()))
    classify = StageJob.for_view(_view(), stage="classify", stage_version=1, priority=Priority.BULK, trigger="t", force=False)
    if seen is not None:
        world.states.put(StageState.from_job(classify, seen, world.clock()))
    read = world.states.get_many

    async def read_then_dispatched(vrid: str, rev: str) -> dict[str, StageState]:
        found = {key: state.model_copy() for key, state in (await read(vrid, rev)).items()}
        world.states.put(StageState.from_job(classify, ProgressStatus.SKIPPED, world.clock()))
        return found

    world.states.get_many = read_then_dispatched  # type: ignore[method-assign]
    outcome = await world.coordinator.redrive_for_followers(
        VRID, REV, "classify", Representative(record_id="copy-1", connector_id="conn-1"), org_id=ORG
    )
    assert outcome is FollowerRedrive.REFUSED
    state = world.state("classify")
    assert state is not None and not state.followers_due


def _state_of(world: _World, stage: str, status: ProgressStatus, org_id: str | None, **fields: object) -> StageState:
    job = StageJob.for_view(_view(), stage=stage, stage_version=1, priority=Priority.BULK, trigger="t", force=False)
    state = StageState.from_job(job, status, world.clock()).model_copy(update={"org_id": org_id, **fields})
    world.states.put(state)
    return state


@pytest.mark.parametrize("state_org", ["org-2", None])
async def test_a_stage_run_again_for_copies_starts_only_from_a_state_of_their_organization(state_org: str | None) -> None:
    world = _World("cloud")
    embed = _state_of(world, "embed", ProgressStatus.COMPLETED, state_org)
    assert not await world.coordinator.has_seen_revision(VRID, REV, org_id=ORG)
    assert await world.coordinator.redrive_for_followers(
        VRID, REV, "classify", Representative(record_id="copy-1", connector_id="conn-1"), org_id=ORG
    ) is FollowerRedrive.UNRECORDED
    assert world.producer.sent == [] and list(world.states.states.values()) == [embed]


@pytest.mark.parametrize("mode", ["cloud", "cpu"])
async def test_a_stage_state_of_another_organization_is_not_claimed(mode: str) -> None:
    world = _World(mode)
    _state_of(world, "embed", ProgressStatus.COMPLETED, ORG)
    classify = _state_of(world, "classify", ProgressStatus.SKIPPED, "org-2", superseded=True)
    assert not await world.coordinator.has_seen_revision(VRID, REV, org_id=ORG)
    assert await world.coordinator.redrive_for_followers(
        VRID, REV, "classify", Representative(record_id="copy-1", connector_id="conn-1"), org_id=ORG
    ) is FollowerRedrive.REFUSED
    assert world.producer.sent == [] and world.state("classify") == classify


@pytest.mark.parametrize("theirs", [True, False])
async def test_a_claim_drops_what_a_run_for_another_organization_left(theirs: bool) -> None:
    world = _World("cloud")
    asked: list[StageState] = []

    async def ran_for_another(state: StageState) -> bool:
        asked.append(state)
        return theirs

    world.coordinator._ran_for_another = ran_for_another
    kept = {"output": "{}", "fingerprint": "f", "paused_output": "p", "paused_fingerprint": "pf"}
    left = _state_of(world, "classify", ProgressStatus.COMPLETED, ORG, record_ids=("rec-9",), **kept)
    assert await world.coordinator.redrive(_view(), "classify", priority=Priority.BULK, force=False) is not None
    state = world.state("classify")
    assert state is not None and state.status is ProgressStatus.QUEUED and [s.record_ids for s in asked] == [left.record_ids]
    assert {name: getattr(state, name) for name in kept} == (dict.fromkeys(kept) if theirs else kept)
