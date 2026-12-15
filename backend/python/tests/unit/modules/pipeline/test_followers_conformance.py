"""The real follower code against the design's invariants.

The real ``FollowerEnrichment``, ``FollowerJobHandler``, ``FollowerPublisher``, ``FollowerSweep`` and
``Coordinator.sweep`` run over a fake graph and the stage-state store fake. A crash is injected after each
store write, the broker drops an accepted message, one copy's settle raises (once, or always), a stale
continuation arrives after a new terminal attempt, a sweep runs between the follower's writes, and two
deliveries of one chain run at once. The invariant after the system settles: no healthy copy still owes, each
got its output exactly once on the fenced CAS, and a poison copy never blocks the others.
"""

import asyncio
import contextlib
import logging

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.coordinator import Coordinator
from app.modules.pipeline.followers import FOLLOWER_EVENT, RevisionState
from app.modules.pipeline.models import FollowerJob
from app.modules.pipeline.policy import DEFAULT_POLICY
from app.modules.pipeline.registry import StageRegistry
from app.services.graph_db.interface.graph_db_provider import (
    DUPLICATE_RECONCILE_GRACE_MS,
)
from tests.support.followers_world import ORG, REV, VRID, Crash, World
from tests.unit.modules.pipeline.fakes import ClassifyStage, RecordingHeadlines

KEY = f"{VRID}:{REV}:classify"
SWEEP_AFTER_MS = 10 * 60 * 1000


def _coordinator(world: World) -> Coordinator:
    registry = StageRegistry()
    registry.register_external("embed")
    registry.register(ClassifyStage())
    return Coordinator(
        registry, world.states, RecordingHeadlines(), world.broker,  # type: ignore[arg-type]
        policy_for=lambda _org: DEFAULT_POLICY, logger=logging.getLogger("t"), clock_ms=world.clock,
        followers=world.publisher,
    )


async def _terminal(world: World, attempt: int = 1) -> None:
    await world.publisher.publish_terminal("org-1", VRID, REV, world.stage, attempt)


async def settle_everything(world: World, *, rounds: int = 12) -> None:
    """Deliveries, then the sweeps a recovery pass runs, with time passing, until nothing moves."""
    coordinator = _coordinator(world)
    for _ in range(rounds):
        with contextlib.suppress(Crash):
            await world.drain()
        world.clock.advance(DUPLICATE_RECONCILE_GRACE_MS + SWEEP_AFTER_MS + 1)
        _ = await coordinator.sweep(queued_older_than_ms=SWEEP_AFTER_MS, limit=100, republish_after_ms=1)
        _ = await world.sweep.run_org("org-1")
        if not world.queue and not [c for c in world.owed() if c not in world.poison]:
            return


def _assert_all_healthy_copies_settled(world: World) -> None:
    healthy = [c for c in world.graph.rows if c not in world.poison]
    assert [c for c in world.owed() if c in healthy] == []
    for copy_id in healthy:
        assert (copy_id, "classify") in world.outputs, copy_id
        assert world.graph.rows[copy_id]["extractionStatus"] == "COMPLETED"


@pytest.mark.asyncio
async def test_a_clean_run_settles_every_copy_and_clears_the_row_once() -> None:
    world = World(copies=5, page=2)
    world.seed_state(ProgressStatus.COMPLETED)
    await _terminal(world)
    await world.drain()
    _assert_all_healthy_copies_settled(world)
    state = world.states.states[KEY]
    assert state.followers_due is False and state.followers_after_key is None


async def _writes_of_a_clean_run() -> int:
    world = World(copies=3, page=2)
    world.seed_state(ProgressStatus.COMPLETED)
    await _terminal(world)
    await world.drain()
    return world.writes


@pytest.mark.asyncio
async def test_a_crash_after_any_store_write_loses_nothing() -> None:
    total = await _writes_of_a_clean_run()
    assert total >= 3
    for crash_at in range(1, total + 2):
        world = World(copies=3, page=2)
        world.seed_state(ProgressStatus.COMPLETED)
        await _terminal(world)
        world.crash_after = crash_at
        await settle_everything(world)
        _assert_all_healthy_copies_settled(world)
        assert world.states.states[KEY].followers_due is False, f"crash at write {crash_at}"


@pytest.mark.asyncio
async def test_a_crash_between_the_terminal_cas_and_the_publish_is_republished_by_the_coordinator_sweep() -> None:
    world = World(copies=3)
    world.seed_state(ProgressStatus.COMPLETED)  # followers_due stands; the publish never happened
    await settle_everything(world)
    _assert_all_healthy_copies_settled(world)


@pytest.mark.asyncio
async def test_an_accepted_follower_message_that_is_lost_is_republished_from_followers_due() -> None:  # M31
    world = World(copies=4, page=2, drop_publishes=1)
    world.seed_state(ProgressStatus.COMPLETED)
    await _terminal(world)
    assert world.queue == []  # the broker accepted it and lost it
    assert world.states.states[KEY].followers_due is True
    await settle_everything(world)
    _assert_all_healthy_copies_settled(world)


@pytest.mark.asyncio
async def test_a_lost_continuation_resumes_from_the_row_key() -> None:  # M34
    world = World(copies=6, page=2)
    world.seed_state(ProgressStatus.COMPLETED)
    await _terminal(world)
    await world.drain(max_deliveries=1)
    world.queue.clear()  # the continuation is lost
    key = world.states.states[KEY].followers_after_key
    assert key == "copy-001"
    reads_before = world.reads["rows_read"]
    await settle_everything(world)
    _assert_all_healthy_copies_settled(world)
    # The republished follower re-reads none of the page it had already settled.
    assert world.reads["rows_read"] - reads_before <= 4 + 1 + 3


@pytest.mark.asyncio
async def test_a_settle_that_raises_once_leaves_a_due_time_and_the_others_settle() -> None:  # M33
    world = World(copies=4)
    world.seed_state(ProgressStatus.COMPLETED)
    world.fail_next_writes = 1
    world.clock.advance(5 * 60 * 1000)  # the copies' original due times are 5 minutes old
    await _terminal(world)
    deliveries = await world.drain()
    assert deliveries == 1  # the delivery was acked: no redelivery
    assert world.enrichment.counters["settle_failed"] == 1
    failed = world.owed()
    assert len(failed) == 1
    due = world.graph.rows[failed[0]]["classifyOwedDueAt"]
    assert due == world.clock() + DUPLICATE_RECONCILE_GRACE_MS
    await settle_everything(world)
    _assert_all_healthy_copies_settled(world)


@pytest.mark.asyncio
async def test_a_poison_copy_never_blocks_the_others() -> None:  # M33, M38
    world = World(copies=6, page=2)
    world.poison = {"copy-001"}
    world.seed_state(ProgressStatus.COMPLETED)
    world.clock.advance(5 * 60 * 1000)  # the copies' original due times are 5 minutes old
    await _terminal(world)
    deliveries = await world.drain()
    assert deliveries == 3  # ceil(6 / 2) pages: no redelivery loop
    assert world.owed() == ["copy-001"]  # only the poison copy is owed; every healthy copy is settled
    _assert_all_healthy_copies_settled(world)
    assert world.graph.rows["copy-001"]["classifyOwedDueAt"] == world.clock() + DUPLICATE_RECONCILE_GRACE_MS
    assert world.states.states[KEY].followers_due is False
    await settle_everything(world, rounds=3)
    assert world.owed() == ["copy-001"]  # the sweep retries it each grace period; still carried by its due time
    assert "classifyOwedDueAt" in world.graph.rows["copy-001"]


@pytest.mark.asyncio
async def test_a_failed_due_time_write_fails_the_delivery() -> None:
    world = World(copies=2)
    world.poison = {"copy-000"}
    world.seed_state(ProgressStatus.COMPLETED)

    async def broken(*_a: object, **_k: object) -> bool:
        raise ConnectionError("graph down")

    world.graph.set_owed_due_time = broken  # type: ignore[method-assign]
    message = world.message(FollowerJobOf(world).model_dump(mode="json", by_alias=True))
    with pytest.raises(ConnectionError):
        _ = [event async for event in world.handler(message)]
    assert world.states.states[KEY].followers_due is True  # nothing was cleared


def FollowerJobOf(world: World, **fields: object) -> FollowerJob:
    base: dict[str, object] = {"org_id": "org-1", "virtual_record_id": VRID, "rev": REV, "stage": world.stage, "row": True, "attempt": 1}
    base.update(fields)
    return FollowerJob.model_validate(base)


@pytest.mark.asyncio
async def test_a_continuation_of_an_old_attempt_is_a_no_op() -> None:  # M36
    world = World(copies=5, page=2)
    world.seed_state(ProgressStatus.COMPLETED)
    await _terminal(world)
    await world.drain(max_deliveries=1)
    old_continuation = world.queue.pop(0)
    # A new terminal attempt: the row is reset for it.
    world.seed_state(ProgressStatus.COMPLETED, attempt=2, followers_after_key=None)
    before = world.states.states[KEY]
    _ = [e async for e in world.handler(world.message(old_continuation))]
    after = world.states.states[KEY]
    assert (after.followers_due, after.followers_after_key, after.attempt) == (True, None, 2) == (
        before.followers_due, before.followers_after_key, before.attempt
    )
    assert world.owed() == ["copy-002", "copy-003", "copy-004"]


@pytest.mark.asyncio
async def test_two_concurrent_deliveries_of_one_chain_settle_everything_and_clear_once() -> None:  # M39
    world = World(copies=5, page=2)
    world.seed_state(ProgressStatus.COMPLETED)
    payload = FollowerJobOf(world).model_dump(mode="json", by_alias=True)
    await asyncio.gather(
        *[_deliver(world, payload) for _ in range(2)]
    )
    await world.drain()
    await settle_everything(world, rounds=4)
    _assert_all_healthy_copies_settled(world)
    assert world.states.states[KEY].followers_due is False


async def _deliver(world: World, payload: dict) -> None:
    _ = [e async for e in world.handler(world.message(payload))]


@pytest.mark.asyncio
async def test_a_sweep_between_the_followers_writes_loses_nothing() -> None:
    world = World(copies=6, page=2)
    world.seed_state(ProgressStatus.COMPLETED)
    await _terminal(world)
    world.clock.advance(DUPLICATE_RECONCILE_GRACE_MS + 1)  # every copy is due for the copy sweep
    await asyncio.gather(world.drain(), world.sweep.run_org("org-1"))
    await settle_everything(world, rounds=4)
    _assert_all_healthy_copies_settled(world)


@pytest.mark.asyncio
async def test_a_due_time_a_follower_wrote_survives_a_settle_that_read_the_state_earlier() -> None:
    world = World(copies=1)
    world.seed_state(ProgressStatus.FAILED, output=None, reason="boom")
    stale_row = dict(world.graph.rows["copy-000"])
    new_due = world.clock() + 12_345
    assert await world.graph.set_owed_due_time("copy-000", REV, "classify", new_due)
    state = world.states.states[KEY]
    await world.enrichment.settle(stale_row, "classify", RevisionState(state, True))
    assert world.graph.rows["copy-000"]["classifyOwedDueAt"] == new_due
    assert world.graph.rows["copy-000"]["classifyOwed"] is True


@pytest.mark.asyncio
async def test_a_due_time_written_after_a_read_that_found_none_survives() -> None:  # M41: null = "must be absent"
    world = World(copies=1)
    world.seed_state(ProgressStatus.FAILED, output=None, reason="boom")
    world.graph.rows["copy-000"].pop("classifyOwedDueAt", None)  # e.g. a FAILED-kept copy: no due time
    stale_row = dict(world.graph.rows["copy-000"])
    new_due = world.clock() + 12_345
    assert await world.graph.set_owed_due_time("copy-000", REV, "classify", new_due)  # a follower's write after the read
    state = world.states.states[KEY]
    await world.enrichment.settle(stale_row, "classify", RevisionState(state, True))
    assert world.graph.rows["copy-000"]["classifyOwedDueAt"] == new_due
    assert world.graph.rows["copy-000"]["classifyOwed"] is True


@pytest.mark.asyncio
async def test_an_in_flight_removal_after_a_null_read_does_not_erase_a_later_due_time() -> None:  # M41, sweep path
    world = World(copies=1)
    world.seed_state(ProgressStatus.IN_PROGRESS, output=None)
    world.graph.rows["copy-000"].pop("classifyOwedDueAt", None)
    stale_row = dict(world.graph.rows["copy-000"])
    new_due = world.clock() + 777
    assert await world.graph.set_owed_due_time("copy-000", REV, "classify", new_due)
    await world.sweep._visit_group(ORG, "classify", VRID, REV, [stale_row])
    assert world.graph.rows["copy-000"]["classifyOwedDueAt"] == new_due


@pytest.mark.asyncio
async def test_the_follower_event_name_is_stable() -> None:
    assert FOLLOWER_EVENT == "followerJob"


@pytest.mark.asyncio
async def test_a_second_terminal_attempt_during_a_chain_keeps_its_flag() -> None:  # M32, M39
    world = World(copies=3)
    world.seed_state(ProgressStatus.COMPLETED)
    original_write = world.graph.settle_owed_copy
    fired = False

    async def settle_then_new_attempt(*args: object, **kwargs: object) -> bool:
        nonlocal fired
        done = await original_write(*args, **kwargs)  # type: ignore[arg-type]
        if not fired:
            fired = True  # a re-run ended meanwhile: attempt 2 owns the row with its own flag
            world.seed_state(ProgressStatus.COMPLETED, attempt=2, followers_after_key=None)
        return done

    world.graph.settle_owed_copy = settle_then_new_attempt  # type: ignore[method-assign]
    await _terminal(world)
    await world.drain()
    state = world.states.states[KEY]
    assert state.attempt == 2 and state.followers_due is True  # the old chain's clear did not land


@pytest.mark.asyncio
async def test_a_superseded_state_redrives_exactly_one_representative_from_the_follower() -> None:  # M17, M25, M6
    from app.modules.pipeline.followers import RepresentativePicker

    world = World(copies=50)
    world.seed_state(ProgressStatus.SKIPPED, output=None, superseded=True)

    async def lease_free(copy_id: str) -> bool:
        return copy_id != "copy-000"  # the smallest key is busy

    world.picker = RepresentativePicker(None, lease_free)
    world.handler._picker = world.picker
    world.graph.rows["copy-001"]["contentRev"] = "moved"  # one copy was reindexed meanwhile: never the pick
    await _terminal(world)
    await world.drain()
    assert [p.record_id for p in world.redriver.picks] == ["copy-002"]
    assert world.model_calls == 1
    assert len(world.owed()) == 50  # nothing is written until the re-run ends and its follower settles them


@pytest.mark.asyncio
async def test_follower_stages_cover_classify_and_entities() -> None:  # M10
    from app.modules.pipeline.followers import FOLLOWER_STAGES

    assert FOLLOWER_STAGES == ("classify", "entities")


@pytest.mark.asyncio
async def test_fast_path_followers_never_write_the_stage_row() -> None:  # M37 (defence in depth)
    world = World(copies=5, page=2)
    world.seed_state(ProgressStatus.COMPLETED)
    before = world.states.states[KEY]
    assert await world.publisher.publish(FollowerJob(org_id="org-1", virtual_record_id=VRID, rev=REV, stage="classify", row=False))
    await world.drain()
    assert world.owed() == []
    assert world.states.states[KEY] == before  # followers_due and followers_after_key untouched


def test_the_pipeline_runtime_registers_no_follower_stage() -> None:  # M29
    from unittest.mock import MagicMock

    from app.modules.pipeline.followers import FOLLOWER_TOPIC
    from app.modules.pipeline.runtime import build_pipeline_runtime

    runtime = build_pipeline_runtime(
        logger=logging.getLogger("t"), config_service=MagicMock(), graph=MagicMock(), sink=MagicMock(),
        document_extraction=MagicMock(), extraction_client=None, record_from_document=lambda doc: doc,  # type: ignore[arg-type]
    )
    assert runtime.registry.names() == ("classify", "entities")
    assert FOLLOWER_TOPIC not in [runtime.registry.topic_for(n) for n in runtime.registry.names()]
    assert runtime.follower_topic == FOLLOWER_TOPIC
