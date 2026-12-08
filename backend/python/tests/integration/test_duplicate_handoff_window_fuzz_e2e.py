"""the duplicate-copy enrichment: the hand-off window under random schedules and fresh seeds, plus the re-run window.

World: the e2e world (``test_duplicate_searchable_while_classifying_e2e``), whose attached twins are indexed with extraction QUEUED,
a ``contentRev`` and no stage state (between the indexed write and ``stage_ingress.on_indexed``).

``test_random_handoff_schedules_end_with_the_twins_classification`` (seeds: 3 fixed + ``DUP_FUZZ_SEEDS``):
  per twin a random pending extraction state (QUEUED / IN_PROGRESS / PAUSED / NOT_STARTED+deferred), inline settle on or off,
  0-3 sweep passes before the hand-off, a random order of (record states, deliver terminal follower job, twin extraction COMPLETED),
  the follower job lost with p=0.5, then 3 sweep passes. Expected: every copy COMPLETED with the twin's output, no marker left,
  and no copy ever observed SKIPPED in between.

``test_a_sweep_visit_while_the_twin_re_runs_does_not_finalise_the_copy``: the twin's lost hand-off is recovered by a re-run of
  the record (``handoff_lost`` -> full run: indexingStatus IN_PROGRESS / QUEUED on the same revision); a copy whose due time falls
  in that run must not be finalised SKIPPED.

"""
from __future__ import annotations

import logging
import os
import random
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.core.org_context import for_org
from app.modules.pipeline.coordinator import Coordinator
from app.modules.pipeline.followers import (
    OWED_RETRY_CAP_MS,
    FollowerEnrichment,
    FollowerJobHandler,
    FollowerPublisher,
    FollowerSweep,
    RepresentativePicker,
)
from app.modules.pipeline.ingress import EMBED
from app.modules.pipeline.models import FollowerJob
from app.modules.pipeline.policy import DEFAULT_POLICY
from app.modules.pipeline.registry import StageRegistry
from app.modules.pipeline.state import GraphStageStateStore
from app.services.graph_db.interface.graph_db_provider import (
    CLASSIFY_OWED_FIELD,
    DUPLICATE_RECONCILE_GRACE_MS,
    ENTITIES_OWED_FIELD,
    OWED_FIELDS,
)
from app.utils.time_conversion import get_epoch_timestamp_in_ms
from tests.integration import test_duplicate_searchable_while_classifying_e2e as e2e
from tests.integration.test_duplicate_searchable_while_classifying_e2e import (  # noqa: F401 - the world fixtures
    named_entities_on,
    world,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]
logger = logging.getLogger("dup-handoff-fuzz")
COMPLETED = ProgressStatus.COMPLETED.value
RECORDS = CollectionNames.RECORDS.value


def _seeds() -> list[int]:
    extra = [int(s) for s in os.environ.get("DUP_FUZZ_SEEDS", "").split(",") if s.strip()]
    return [7, 1234, 99991, *extra]


class _Broker:
    def __init__(self) -> None:
        self.queue: list[dict] = []

    async def send_event(self, topic: str, event_type: str, payload: dict, key: str | None = None) -> bool:
        self.queue.append(payload)
        return True


def _rig(world: e2e._World):  # noqa: F811, ANN202
    g = world.graph
    states = GraphStageStateStore(g)
    registry = StageRegistry()
    registry.register_external(EMBED)
    broker = _Broker()
    coordinator = Coordinator(registry, states, MagicMock(), broker, policy_for=lambda _o: DEFAULT_POLICY, logger=logger)  # type: ignore[arg-type]
    io = e2e._RecordingIO()
    clock = [get_epoch_timestamp_in_ms()]
    enrichment = FollowerEnrichment(g, states, lambda _j: io, logger=logger, clock_ms=lambda: clock[0])  # type: ignore[arg-type]
    publisher = FollowerPublisher(broker, states, logger=logger)  # type: ignore[arg-type]
    handler = FollowerJobHandler(g, states, enrichment, publisher, coordinator, RepresentativePicker(), logger=logger)
    sweep = FollowerSweep(g, states, enrichment, coordinator, RepresentativePicker(), logger=logger, clock_ms=lambda: clock[0])
    return g, states, io, clock, handler, sweep


async def _due_pass(g, sweep, clock: list[int], org_id: str, working: tuple[str, ...] = ()) -> None:
    """The next sweep pass that finds due every copy the last one deferred: at least a grace period later, and no earlier than their due times
    (a copy that could not be settled waits as long as it has owed, at most ``OWED_RETRY_CAP_MS``).

    ``working`` are the twins whose classification is running: a running classification keeps stamping ``lastExtractionTimestamp``, so each is
    stamped at the new time. Left at its first stamp, the simulated clock would age it past stale recovery's window and the sweep would rightly
    treat it as abandoned (nothing to wait for), which is not the schedule these tests drive."""
    horizon = clock[0] + OWED_RETRY_CAP_MS + DUPLICATE_RECONCILE_GRACE_MS
    dues = [row[due] for stage, (_marker, due) in OWED_FIELDS.items() for row in await g.owed_copies_due(org_id, stage, horizon, None, 1000)]
    clock[0] = max(clock[0] + DUPLICATE_RECONCILE_GRACE_MS + 1, max(dues, default=0))
    for twin_id in working:
        twin = await g.get_document(twin_id, RECORDS)
        if twin is not None and twin.get("extractionStatus") == "IN_PROGRESS":
            assert await g.update_node(twin_id, RECORDS, {"lastExtractionTimestamp": clock[0]})
    _ = await sweep.run_org(org_id)


async def _observe(g, attached, seen: dict[str, set]) -> None:
    for f in attached:
        copy = await g.get_document(f.copy_id, RECORDS)
        seen.setdefault(f.copy_id, set()).add((copy.get("extractionStatus"), copy.get("reason")))


@pytest.mark.parametrize("seed", _seeds())
async def test_random_handoff_schedules_end_with_the_twins_classification(world: e2e._World, seed: int) -> None:  # noqa: F811
    rng = random.Random(seed)
    g, states, io, clock, handler, sweep = _rig(world)
    processor = e2e._processor(world)
    inline = rng.random() < 0.5
    if inline:
        processor.settle_owed_copy = sweep.settle_copy
    attached = [f for n, f in world.files.items() if n.startswith("attached")]
    twins = tuple(f.twin_id for f in attached)
    pending_states = [("QUEUED", None), ("IN_PROGRESS", None), ("PAUSED", None), ("NOT_STARTED", True)]
    plan = {}
    seen: dict[str, set] = {}
    with for_org(world.org_id, job="dup-handoff-fuzz"):
        for f in attached:
            status, deferred = rng.choice(pending_states)
            fields = {"extractionStatus": status}
            if status == "IN_PROGRESS":
                fields["lastExtractionTimestamp"] = clock[0]  # the stage's headline write stamps a classification it starts
            if deferred:
                fields["extractionDeferred"] = True
            assert await g.update_node(f.twin_id, RECORDS, fields)
            plan[f.copy_id] = (status, deferred)
        order = list(attached)
        rng.shuffle(order)
        for f in order:
            doc = await g.get_document(f.copy_id, RECORDS)
            assert (await processor._check_duplicate_by_md5(f.content, dict(doc))).skip_indexing is True
        await _observe(g, attached, seen)
        for _ in range(rng.randint(0, 3)):
            await _due_pass(g, sweep, clock, world.org_id, twins)
            await _observe(g, attached, seen)
        lost = 0
        for f in order:
            steps = ["states", "twin"]
            rng.shuffle(steps)
            for step in steps:
                if step == "twin":
                    assert await g.update_node(f.twin_id, RECORDS, {"extractionStatus": COMPLETED, "extractionDeferred": False})
                    continue
                embed = e2e._state(world, f, EMBED, "").model_copy(update={"followers_due": False, "output": None})
                assert await states.create_if_absent(embed)
                for stage, output in (("classify", '{"summary": "%s", "resolutionSnapshot": {"entries": []}}' % f.vrid),
                                      ("entities", '{"mentionSnapshot": {"nodes": [], "values": []}}')):
                    assert await states.create_if_absent(e2e._state(world, f, stage, output))
                    if rng.random() < 0.5:
                        lost += 1
                        continue  # the terminal follower job is lost; the sweep (followersDue / due time) carries it
                    await handler.handle(FollowerJob(org_id=world.org_id, virtual_record_id=f.vrid, rev=f.rev, stage=stage,
                                                     row=True, attempt=1))
            if rng.random() < 0.3:
                await _due_pass(g, sweep, clock, world.org_id, twins)
                await _observe(g, attached, seen)
        for _ in range(3):
            await _due_pass(g, sweep, clock, world.org_id, twins)
            await _observe(g, attached, seen)

    wrong = []
    for f in attached:
        copy = await g.get_document(f.copy_id, RECORDS)
        ever_skipped = any(s == ProgressStatus.SKIPPED.value for s, _ in seen[f.copy_id])
        left = [m for m in (CLASSIFY_OWED_FIELD, ENTITIES_OWED_FIELD) if copy.get(m)]
        # A copy of a twin whose classification waits for first use owes no classification (promotion: "owes only what
        # applies"); it must still never be finalised SKIPPED and must not stay owed.
        deferred_ok = plan[f.copy_id][1] and copy.get("extractionStatus") == ProgressStatus.NOT_STARTED.value
        classified = f.copy_id in io.classified and copy.get("extractionStatus") == COMPLETED
        if not (classified or deferred_ok) or ever_skipped or left:
            wrong.append((f.copy_id, plan[f.copy_id], copy.get("extractionStatus"), copy.get("reason"), sorted(seen[f.copy_id], key=str), left))
    print(f"seed={seed} inline={inline} lost={lost} wrong={len(wrong)}/{len(attached)} sample={wrong[:2]}")
    assert not wrong, (seed, inline, wrong[:3])


@pytest.mark.parametrize("rerun_status", ["IN_PROGRESS", "QUEUED"])
async def test_a_sweep_visit_while_the_twin_re_runs_does_not_finalise_the_copy(world: e2e._World, rerun_status: str) -> None:  # noqa: F811
    g, states, io, clock, handler, sweep = _rig(world)
    processor = e2e._processor(world)
    attached = [f for n, f in world.files.items() if n.startswith("attached")]
    seen: dict[str, set] = {}
    with for_org(world.org_id, job="dupfuzz-rerun"):
        for f in attached:
            doc = await g.get_document(f.copy_id, RECORDS)
            assert (await processor._check_duplicate_by_md5(f.content, dict(doc))).skip_indexing is True
        # The hand-off is lost; the copy is deferred once (pending twin).
        clock[0] += DUPLICATE_RECONCILE_GRACE_MS + 1
        _ = await sweep.run_org(world.org_id)
        await _observe(g, attached, seen)
        # The twin's next event finds the hand-off lost and runs the record in full: it is indexing again, same revision.
        for f in attached:
            assert await g.update_node(f.twin_id, RECORDS, {"indexingStatus": rerun_status})
        clock[0] += DUPLICATE_RECONCILE_GRACE_MS + 1
        _ = await sweep.run_org(world.org_id)
        await _observe(g, attached, seen)
        # The re-run ends: indexed, hand-off recorded, stages finish, followers delivered.
        for f in attached:
            assert await g.update_node(f.twin_id, RECORDS, {"indexingStatus": COMPLETED})
            embed = e2e._state(world, f, EMBED, "").model_copy(update={"followers_due": False, "output": None})
            assert await states.create_if_absent(embed)
            for stage, output in (("classify", '{"summary": "%s", "resolutionSnapshot": {"entries": []}}' % f.vrid),
                                  ("entities", '{"mentionSnapshot": {"nodes": [], "values": []}}')):
                assert await states.create_if_absent(e2e._state(world, f, stage, output))
                await handler.handle(FollowerJob(org_id=world.org_id, virtual_record_id=f.vrid, rev=f.rev, stage=stage,
                                                 row=True, attempt=1))
            assert await g.update_node(f.twin_id, RECORDS, {"extractionStatus": COMPLETED})
        for _ in range(3):
            clock[0] += DUPLICATE_RECONCILE_GRACE_MS + 1
            _ = await sweep.run_org(world.org_id)
    wrong = []
    for f in attached:
        copy = await g.get_document(f.copy_id, RECORDS)
        if copy.get("extractionStatus") != COMPLETED or f.copy_id not in io.classified:
            wrong.append((f.copy_id, copy.get("extractionStatus"), copy.get("reason"), sorted(seen[f.copy_id], key=str)))
    print(f"rerun={rerun_status} wrong={len(wrong)}/{len(attached)} sample={wrong[:2]}")
    assert not wrong, (rerun_status, wrong[:3])


async def test_a_twin_whose_handoff_never_comes_keeps_its_copies_owed_and_reads_each_once_per_grace(world: e2e._World) -> None:  # noqa: F811
    g, states, io, clock, handler, sweep = _rig(world)
    processor = e2e._processor(world)
    attached = [f for n, f in world.files.items() if n.startswith("attached")]
    with for_org(world.org_id, job="dupfuzz-never"):
        for f in attached:
            doc = await g.get_document(f.copy_id, RECORDS)
            assert (await processor._check_duplicate_by_md5(f.content, dict(doc))).skip_indexing is True
        visits = []
        for _ in range(6):
            # half a grace period per pass: a copy is read at most every other pass
            clock[0] += DUPLICATE_RECONCILE_GRACE_MS // 2 + 1
            visits.append(await sweep.run_org(world.org_id))
    for f in attached:
        copy = await g.get_document(f.copy_id, RECORDS)
        assert copy.get("extractionStatus") == ProgressStatus.NOT_STARTED.value, copy.get("extractionStatus")
        assert copy.get(CLASSIFY_OWED_FIELD) is True
    print(f"visits per half-grace pass: {visits}")
    # two stages per copy; never more than once per grace period per stage
    assert sum(visits) <= len(attached) * 2 * 4, visits
