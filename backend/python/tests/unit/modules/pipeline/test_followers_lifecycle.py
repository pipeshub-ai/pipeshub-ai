"""Duplicate copies through the lifecycle of their revision's stages (TC-13 a-e).

The real follower code (settle, follower job, copy sweep, ``Coordinator.sweep``) runs over the fake graph and
stage-state store of ``tests.support.followers_world``. No service is needed, so this runs in the unit tier.
Per-writer coverage of the markers (TC-13 f) is ``test_owed_markers_leave_with_the_revision.py``.
"""

import logging

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.coordinator import Coordinator
from app.modules.pipeline.followers import RepresentativePicker
from app.modules.pipeline.policy import DEFAULT_POLICY
from app.modules.pipeline.registry import StageRegistry
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_GRACE_MS,
    OWED_FIELDS,
)
from tests.support.followers_world import ORG, REV, VRID, World
from tests.unit.modules.pipeline.fakes import ClassifyStage, RecordingHeadlines

SWEEP_AFTER_MS = 10 * 60 * 1000
STAGES = [("classify",), ("entities",), ("classify", "entities")]
# How the revision's twin left it: each ends the queued stage job STALE (superseded).
TWIN_EVENTS = ["deleted", "trashed", "reindexed_with_new_content", "force_reindexed"]


def _world(copies: int, stages: tuple[str, ...], **kwargs: object) -> World:
    world = World(copies=0, **kwargs)  # type: ignore[arg-type]
    for index in range(copies):
        world.add_copy(f"copy-{index:03d}", stages=stages)
    return world


def _coordinator(world: World) -> Coordinator:
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(ClassifyStage())
    return Coordinator(
        registry, world.states, RecordingHeadlines(), world.broker,  # type: ignore[arg-type]
        policy_for=lambda _org: DEFAULT_POLICY, logger=logging.getLogger("t"), clock_ms=world.clock,
        followers=world.publisher,
    )


def _owing(world: World, stage: str) -> list[str]:
    return world.owed(stage)


async def _stage_ends(world: World, stage: str, status: ProgressStatus, *, attempt: int = 1, **fields: object) -> None:
    world.seed_state(status, stage=stage, attempt=attempt, **fields)
    await world.publisher.publish_terminal(ORG, VRID, REV, stage, attempt)


@pytest.mark.asyncio
@pytest.mark.parametrize("stages", STAGES, ids=["classify", "entities", "both"])
@pytest.mark.parametrize("event", TWIN_EVENTS)
async def test_a_twin_that_leaves_while_its_stages_are_queued_still_enriches_every_copy(
    event: str, stages: tuple[str, ...]
) -> None:  # M6, M11, M25
    world = _world(12, stages)
    # The stage jobs end STALE: the revision's owner left (or changed) while they were queued.
    for stage in stages:
        await _stage_ends(world, stage, ProgressStatus.SKIPPED, output=None, superseded=True, reason=event)
    await world.drain()
    # Nothing is written until a representative's re-run ends; one pick, one model call, per stage.
    assert world.model_calls == len(stages)
    assert len({p.record_id for p in world.redriver.picks}) == 1
    for stage in stages:
        assert len(_owing(world, stage)) == 12
    # The representative's run completes: its follower settles all the others from the COMPLETED state.
    for stage in stages:
        await _stage_ends(world, stage, ProgressStatus.COMPLETED, attempt=2)
    await world.drain()
    for stage in stages:
        assert _owing(world, stage) == []
        assert all((c, stage) in world.outputs for c in world.graph.rows), stage
    if "classify" in stages:
        assert all(r["extractionStatus"] == "COMPLETED" for r in world.graph.rows.values())


@pytest.mark.asyncio
async def test_a_failed_revision_keeps_the_marker_until_a_rerun_succeeds_with_no_copy_sweep_in_between() -> None:
    """(d) FAILED, then a later automatic or user re-run of the same revision ends COMPLETED (M15, M25, M26)."""
    world = _world(5, ("classify",))
    await _stage_ends(world, "classify", ProgressStatus.FAILED, output=None, reason="provider down")
    await world.drain()
    for row in world.graph.rows.values():
        assert row["extractionStatus"] == "FAILED"
        assert row[OWED_FIELDS["classify"][0]] is True, "FAILED keeps the marker"
        assert OWED_FIELDS["classify"][1] not in row, "and no due time: the copy sweep never reads it"
    # Time passes, but nothing may visit the copies: they are carried by the revision's next outcome.
    world.clock.advance(DUPLICATE_RECONCILE_GRACE_MS * 5)
    _ = await world.sweep.run_org(ORG)
    assert not world.sweep_visits
    # The re-run succeeds; its follower (no sweep needed) settles them.
    await _stage_ends(world, "classify", ProgressStatus.COMPLETED, attempt=2)
    await world.drain()
    assert _owing(world, "classify") == []
    assert all(r["extractionStatus"] == "COMPLETED" for r in world.graph.rows.values())
    assert not world.sweep_visits, "settled by the follower, never by the copy sweep"


@pytest.mark.asyncio
async def test_a_crash_between_the_rerun_settle_and_its_publish_is_recovered_from_followers_due() -> None:
    """(d, crash) The worker stops after the terminal CAS and before the publish (M26, M28)."""
    world = _world(5, ("classify",))
    await _stage_ends(world, "classify", ProgressStatus.FAILED, output=None, reason="provider down")
    await world.drain()
    world.seed_state(ProgressStatus.COMPLETED, stage="classify", attempt=2)  # followers_due stands; no publish
    assert world.queue == []
    world.clock.advance(SWEEP_AFTER_MS + 1)
    _ = await _coordinator(world).sweep(queued_older_than_ms=SWEEP_AFTER_MS, limit=100, republish_after_ms=1)
    await world.drain()
    assert _owing(world, "classify") == []
    assert all(r["extractionStatus"] == "COMPLETED" for r in world.graph.rows.values())


@pytest.mark.asyncio
async def test_fifty_owed_copies_on_a_stale_revision_cost_one_model_call() -> None:  # M17, M25
    """(e) One lease busy, one copy reindexed mid-run: exactly 1 model call, every other copy settled."""
    world = _world(50, ("classify",))

    async def lease_free(copy_id: str) -> bool:
        return copy_id != "copy-000"  # the smallest key is busy

    world.picker = RepresentativePicker(None, lease_free)
    world.handler._picker = world.picker
    world.sweep._picker = world.picker
    await _stage_ends(world, "classify", ProgressStatus.SKIPPED, output=None, superseded=True)
    await world.drain()
    assert world.model_calls == 1
    assert [p.record_id for p in world.redriver.picks] == ["copy-001"]
    moved = world.graph.rows["copy-001"]  # the pick's copy is reindexed mid-run: the write drops its markers (D9)
    moved["contentRev"] = "reindexed-meanwhile"
    for marker, due in OWED_FIELDS.values():
        moved.pop(marker, None)
        moved.pop(due, None)
    await _stage_ends(world, "classify", ProgressStatus.COMPLETED, attempt=2)
    await world.drain()
    assert world.model_calls == 1
    settled = [k for k, r in world.graph.rows.items() if (k, "classify") in world.outputs]
    assert len(settled) == 49 and "copy-001" not in settled
    assert "copy-001" not in {k for (k, _s) in world.outputs}, "no old output reaches a copy that moved on"
    assert _owing(world, "classify") == []


@pytest.mark.asyncio
async def test_a_copy_whose_only_candidate_lease_is_busy_stays_due_for_the_copy_sweep() -> None:
    """The sweep starts no replacement stage when no representative can be picked (the only copy's lease is busy); it must not clear the copy's due
    time then, or the copy is never visited again and nothing carries it."""
    world = _world(1, ("classify",))

    async def lease_free(_copy_id: str) -> bool:
        return False

    world.picker = RepresentativePicker(None, lease_free)
    world.handler._picker = world.picker
    world.sweep._picker = world.picker
    await _stage_ends(world, "classify", ProgressStatus.SKIPPED, output=None, superseded=True)
    await world.drain()
    due_field = OWED_FIELDS["classify"][1]
    row = world.graph.rows["copy-000"]
    row[due_field] = world.clock.now_ms - 1      # the copy is due
    world.clock.advance(DUPLICATE_RECONCILE_GRACE_MS * 2)
    _ = await world.sweep.run_org(ORG)
    assert not world.redriver.picks, "no stage was started"
    assert world.graph.rows["copy-000"].get(due_field) is not None, "the copy stays due"
    assert row.get("classifyOwed") is True


@pytest.mark.asyncio
async def test_a_redrive_that_is_refused_leaves_the_copy_due_for_the_copy_sweep() -> None:
    """REFUSED (another run owns the state, or it is not claimable) starts no stage job and no follower, so nothing durable carries the copy."""
    world = _world(1, ("classify",))
    await _stage_ends(world, "classify", ProgressStatus.SKIPPED, output=None, superseded=True)
    await world.drain()
    due_field = OWED_FIELDS["classify"][1]
    row = world.graph.rows["copy-000"]
    row[due_field] = world.clock.now_ms - 1
    world.redriver.claimed.add(("vr-1", row["contentRev"], "classify"))      # the next redrive of this revision is refused
    world.clock.advance(DUPLICATE_RECONCILE_GRACE_MS * 2)
    _ = await world.sweep.run_org(ORG)
    assert world.graph.rows["copy-000"].get(due_field) is not None, "the copy stays due"
