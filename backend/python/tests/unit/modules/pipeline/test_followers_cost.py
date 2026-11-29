"""Cost gates of the follower design on the bench corpus's duplicate-group shape (TC-14).

``data/bench_group_sizes.tsv`` is the size histogram (group size, number of groups) of the bench corpus's
manifest for groups of 2 or more files, so CI does not need the bench checkout.
"""

import math
from pathlib import Path

import pytest

from app.config.constants.arangodb import ProgressStatus
from app.modules.pipeline.followers import FOLLOWER_PAGE
from tests.support.followers_world import REV, VRID, World

HISTOGRAM = Path(__file__).parent / "data" / "bench_group_sizes.tsv"


def _sizes() -> list[int]:
    return sorted({int(line.split("\t")[0]) for line in HISTOGRAM.read_text().splitlines() if line})


async def _run_group(size: int) -> World:
    copies = size - 1  # one twin and n - 1 copies
    world = World(copies=0)
    for index in range(copies):
        world.add_copy(f"copy-{index:04d}", stages=("classify", "entities"))
    world.seed_state(ProgressStatus.COMPLETED, stage="classify", output='{"resolutionSnapshot": {}}')
    world.seed_state(
        ProgressStatus.COMPLETED, stage="entities", output='{"mentionSnapshot": {}}',
    )
    for stage in ("classify", "entities"):
        await world.publisher.publish_terminal("org-1", VRID, REV, stage, 1)
    await world.drain()
    return world


@pytest.mark.asyncio
@pytest.mark.parametrize("size", _sizes())
async def test_settle_and_follower_jobs_are_linear_per_group(size: int) -> None:
    world = await _run_group(size)
    copies = size - 1
    assert world.owed("classify") == [] and world.owed("entities") == []
    # Successful settle CAS <= 2(n - 1): two stages per copy. Printed for the record.
    assert world.reads["settle_cas"] <= 2 * copies
    # Follower jobs per (vrid, rev, stage) = ceil((n - 1) / 64), each with at most 64 settles.
    assert world.sent == 2 * math.ceil(copies / FOLLOWER_PAGE) + (0)
    # 0 resolver and 0 model calls: every state has a snapshot.
    assert world.resolver_calls == 0 and world.model_calls == 0
    print(f"group n={size}: settle_cas={world.reads['settle_cas']} follower_jobs={world.sent}")


def test_the_largest_group_takes_six_follower_jobs_per_stage_at_338() -> None:
    assert math.ceil(337 / FOLLOWER_PAGE) == 6
    assert 338 in _sizes()


@pytest.mark.asyncio
async def test_the_copy_sweep_reads_at_most_one_page_per_stage_with_nothing_due() -> None:
    world = World(copies=1)
    for index in range(2000):
        world.add_copy(f"later-{index:05d}", stages=("classify", "entities"))
    world.clock.advance(-1)  # nothing is due
    world.reads["sweep_rows"] = 0
    assert await world.sweep.run_org("org-1") == 0
    assert world.reads["sweep_rows"] <= 1000  # 2 stages x one page of 500 at most; none is due, so none is read


@pytest.mark.asyncio
async def test_a_copy_is_visited_by_the_copy_sweep_at_most_once() -> None:
    world = World(copies=8)
    world.seed_state(ProgressStatus.IN_PROGRESS, output=None)  # the stage is running: the visit removes the due time
    world.clock.advance(10 * 60 * 1000 + 1)
    for _ in range(5):
        _ = await world.sweep.run_org("org-1")
        world.clock.advance(10 * 60 * 1000 + 1)
    assert max(world.sweep_visits.values()) == 1
    assert len(world.sweep_visits) == 8
    assert world.owed() == [f"copy-{i:03d}" for i in range(8)]  # still marked: the terminal outcome carries them


@pytest.mark.asyncio
async def test_a_republished_follower_resumes_without_rereading_settled_pages() -> None:  # M34
    world = World(copies=130, page=64)
    world.poison = {f"copy-{i:03d}" for i in range(10)}  # stay marked: a restart from "" would read them again
    world.seed_state(ProgressStatus.COMPLETED)
    await world.publisher.publish_terminal("org-1", VRID, REV, "classify", 1)
    await world.drain(max_deliveries=1)
    world.queue.clear()  # the continuation is lost; the row says copy-063
    assert world.states.states[f"{VRID}:{REV}:classify"].followers_after_key == "copy-063"
    before = world.reads["rows_read"]
    await world.publisher.publish_terminal("org-1", VRID, REV, "classify", 1)
    await world.drain()
    assert world.reads["rows_read"] - before <= (130 - 64) + 1  # the 66 left and the peek; none of page one again
    assert world.owed() == sorted(world.poison)


# M35 (a second admission pool for followers) is covered where the pools are wired: test_indexing_main.py
# ::TestStartKafkaConsumers::test_success_non_neo4j (the follower consumer shares the record consumer's gates).


@pytest.mark.asyncio
async def test_entities_without_a_snapshot_and_without_a_live_twin_resolve_per_copy_today() -> None:
    """, pinned as it is. A v1 entities output (no ``mentionSnapshot``) whose twin is gone is persisted for each
    copy, so the resolver runs once per copy, not once per revision as the classify side does (``resolved`` is counted once
    there). The design's "<= 1 per revision" holds for the snapshot and live-twin cases only. Changing this to once per
    revision means keeping the first copy's mentions as the snapshot; this test then asserts ``<= 1``."""
    copies = 7
    world = World(copies=0)
    for index in range(copies):
        world.add_copy(f"copy-{index:04d}", stages=("entities",))
    world.seed_state(ProgressStatus.COMPLETED, stage="entities", output='{"entities": []}')
    await world.publisher.publish_terminal("org-1", VRID, REV, "entities", 1)
    await world.drain()
    assert world.owed("entities") == []
    assert world.resolver_calls == copies


@pytest.mark.asyncio
async def test_a_classification_without_a_snapshot_and_without_a_live_twin_resolves_once_per_revision() -> None:
    """TC-14: the gate "<= 1 resolution per revision without a snapshot" on the classify side (the entities side is pinned
    above): the first copy resolves and keeps the snapshot with the state, the other six settle by key."""
    copies = 7
    world = World(copies=0)
    for index in range(copies):
        world.add_copy(f"copy-{index:04d}", stages=("classify",))
    world.seed_state(ProgressStatus.COMPLETED, stage="classify", output='{"summary": "s"}')
    await world.publisher.publish_terminal("org-1", VRID, REV, "classify", 1)
    await world.drain()
    assert world.owed("classify") == []
    assert world.resolver_calls == 1
    assert world.model_calls == 0
