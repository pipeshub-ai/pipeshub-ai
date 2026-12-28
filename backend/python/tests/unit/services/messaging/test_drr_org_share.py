"""Each org gets a share of the buffer while other orgs have work, so one org's bulk sync cannot fill it."""
from __future__ import annotations

from app.services.messaging.scheduling.drr_scheduler import DRRScheduler
from app.services.messaging.scheduling.interface import (
    EnqueueResult,
    FairSchedulerConfig,
)


def _scheduler(floor: int = 10) -> DRRScheduler:
    return DRRScheduler(FairSchedulerConfig(
        enabled=True, max_buffered_messages=100, max_per_entity_messages=100, tier_level=False, org_share_floor=floor,
    ))


def _fill(s: DRRScheduler, org: str, connector: str, n: int) -> list[EnqueueResult]:
    return [s.enqueue((org, connector), i) for i in range(n)]


def test_one_org_alone_leaves_the_floor_free_for_the_next() -> None:
    s = _scheduler()
    results = _fill(s, "a", "drive", 100)
    assert results.count(EnqueueResult.ACCEPTED) == 90
    assert results[-1] is EnqueueResult.ENTITY_FULL  # the lane stops, it is not a full buffer
    assert _fill(s, "b", "slack", 1) == [EnqueueResult.ACCEPTED]


def test_with_two_orgs_the_bulk_org_is_held_to_half_and_the_other_reads_on() -> None:
    s = _scheduler()
    _fill(s, "a", "drive", 90)
    _fill(s, "b", "slack", 5)
    assert s.enqueue(("a", "drive"), "x") is EnqueueResult.ENTITY_FULL
    while s.pending_count_for(("a",)) > 50:
        s.dequeue(key_allowed=lambda key: key[0] == "a")
    assert s.enqueue(("a", "drive"), "x") is EnqueueResult.ENTITY_FULL  # at its share of 50
    assert _fill(s, "b", "slack", 30).count(EnqueueResult.ACCEPTED) == 30


def test_the_share_is_off_at_floor_zero() -> None:
    assert _fill(_scheduler(floor=0), "a", "drive", 100).count(EnqueueResult.ACCEPTED) == 100


def test_without_an_org_level_there_is_no_share() -> None:
    s = DRRScheduler(FairSchedulerConfig(
        enabled=True, key_fields=("connectorId",), max_buffered_messages=100, max_per_entity_messages=100,
        tier_level=False, org_share_floor=10,
    ))
    assert [s.enqueue(("drive",), i) for i in range(100)].count(EnqueueResult.ACCEPTED) == 100


def test_a_planner_can_ask_ahead_what_enqueue_would_refuse() -> None:
    """Kafka's fetch-back plans by ``over_org_share`` so it never reserves room for an org enqueue then refuses."""
    s = _scheduler()
    _fill(s, "a", "drive", 90)
    assert s.over_org_share(("a", "drive"))
    assert s.enqueue(("a", "drive"), "x") is EnqueueResult.ENTITY_FULL
    assert not s.over_org_share(("b", "slack"))
    assert s.enqueue(("b", "slack"), "y") is EnqueueResult.ACCEPTED
