"""Which lane a connector is given: the edition hook and its OSS default.

The lane map (``assignment.py``) records one lane per connector. *Which* lane
is a policy decision, so it is made here, by a pure function the edition can
replace through ``app.edition_services``:

- ``choose_connector_lane(request, snapshot)`` returns a lane number, or
  ``KEEP_CURRENT`` to leave a connector that already has a valid lane where it
  is. It sees the connector (id, org, class, type) and a snapshot of every
  lane's load, read from Redis in the same round trip that found the
  connector unassigned. The store commits the answer only if no other
  assignment changed the snapshot in the meantime, and otherwise asks again
  with a fresh one, so the hook never has to think about concurrency.
- ``admin_lane_move_allowed(org_id, connector_id)`` says whether an
  administrator may move a connector to another lane. Never, here: the open
  source edition moves a connector only during the one-time upgrade fix-up and
  when the lane count is lowered.
- ``lane_pool_for_org(redis, org_id)`` names the pool of lanes an org's
  connectors belong in, read once per placement and passed to the rule as
  ``LaneRequest.pool``. ``None`` here: every connector is in one pool. Paired
  with ``INDEXING_CONSUME_LANES``, which makes an indexing replica read only
  some lanes, an edition can give a group of orgs lanes and replicas of their own.

An edition can pin a connector to a lane of its own, weight lanes, keep a
group of orgs on lanes of their own, or allow admin-triggered moves by
replacing these functions; ``LaneSnapshot.fields``
carries the whole meta hash, so per-lane fields an edition keeps there reach
its rule without any change here.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.services.redis.connection_provider import RedisClient

__all__ = [
    "BUSY_READING_MAX_AGE_MS",
    "KEEP_CURRENT",
    "ConnectorClass",
    "KeepCurrent",
    "LaneChoice",
    "LaneLoad",
    "LaneRequest",
    "LaneRequestReason",
    "LaneSnapshot",
    "admin_lane_move_allowed",
    "choose_connector_lane",
    "is_large_class",
    "lane_org",
    "lane_owner",
    "lane_pool_for_org",
    "max_lanes_per_org",
]

#: The owner recorded for a connector whose events carry no org.
NO_ORG: Final = "-"


def lane_org(org_id: str | None) -> str:
    """The owner a connector's lane is recorded under."""
    return org_id or NO_ORG


def max_lanes_per_org() -> int:
    """How many lanes one org's connectors may spread over (``INDEXING_MAX_LANES_PER_ORG``, default 16)."""
    try:
        return max(1, int(os.getenv("INDEXING_MAX_LANES_PER_ORG", "16")))
    except ValueError:
        return 16


def lane_owner(snapshot: LaneSnapshot, lane: int) -> str | None:
    """The org lane ``lane`` belongs to, or None while no org has claimed it."""
    return snapshot.fields.get(f"org:{lane}") or None

# A busy reading older than this is ignored, so a stopped indexer does not
# freeze placement on whatever it last saw.
BUSY_READING_MAX_AGE_MS: Final = 5 * 60 * 1000


class ConnectorClass(StrEnum):
    """How much traffic a connector is expected to bring.

    ``team`` connectors sync whole workspaces and are where six-figure
    backlogs come from; the rest are small.
    """

    TEAM = "team"
    PERSONAL = "personal"
    KB = "kb"
    SYSTEM = "system"


def is_large_class(connector_class: str) -> bool:
    """Counted as a large occupant of its lane. Must agree with the Lua scripts."""
    return connector_class == ConnectorClass.TEAM.value


class LaneRequestReason(StrEnum):
    """Why a lane is being chosen."""

    # No entry yet: a new connector, or an existing one seen for the first time.
    FIRST_ASSIGNMENT = "first_assignment"
    # Its entry names a lane the current lane count no longer has.
    LANE_OUT_OF_RANGE = "lane_out_of_range"
    # The one-time upgrade fix-up separating connectors that share a hash lane.
    UPGRADE = "upgrade"
    # An administrator asked for it (only if admin_lane_move_allowed says so).
    ADMIN = "admin"


class KeepCurrent:
    """Leave the connector on the lane it already has."""

    _instance: KeepCurrent | None = None

    def __new__(cls) -> KeepCurrent:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "KEEP_CURRENT"


KEEP_CURRENT: Final = KeepCurrent()

LaneChoice = int | KeepCurrent


@dataclass(frozen=True)
class LaneRequest:
    """The connector a lane is being chosen for."""

    connector_id: str
    connector_class: str
    # Where hashing puts it: today's lane for a connector that predates the map.
    hash_lane: int
    reason: LaneRequestReason = LaneRequestReason.FIRST_ASSIGNMENT
    org_id: str | None = None
    # The connector type (e.g. "SLACK"), when the caller knows it.
    connector_type: str | None = None
    # Its lane now, when it has one inside the current lane count. The
    # snapshot's counts already leave the connector itself out.
    current_lane: int | None = None
    # From ``lane_pool_for_org``; None means the one shared pool.
    pool: str | None = None


@dataclass(frozen=True)
class LaneLoad:
    """What is on one lane, as last recorded."""

    lane: int
    large: int = 0
    small: int = 0
    # The indexing service last saw this lane's oldest unfinished event more
    # than five minutes old, and that reading is itself recent.
    busy: bool = False


@dataclass(frozen=True)
class LaneSnapshot:
    """Every lane's load, read atomically with the connector's own entry."""

    lane_count: int
    lanes: tuple[LaneLoad, ...]
    # Bumped by every write that can change a placement; the store's commit
    # is refused if it moved since this snapshot was read.
    version: int = 0
    # Redis's clock when the snapshot was read.
    now_ms: int = 0
    # The raw meta hash, for edition rules that keep their own fields in it.
    fields: Mapping[str, str] = field(default_factory=dict)


def _score(load: LaneLoad) -> tuple[int, int, int]:
    return (load.large, int(load.busy), load.small)


def choose_connector_lane(request: LaneRequest, snapshot: LaneSnapshot, *, max_lanes: int | None = None) -> LaneChoice:
    """The OSS rule: a lane of the connector's own org, never one shared with another org.

    In order: the lane it is on, when its org owns it, or no org does and no other connector is on it (a lane from
    before lanes had owners, claimed in place); else a lane its org owns that no connector is on (the least busy, its hash lane first);
    else, while its org has fewer than ``max_lanes`` (default ``max_lanes_per_org``), an empty lane no org owns, or a new lane
    (``snapshot.lane_count``); else its org's
    least-loaded lane: fewest large connectors, then not busy, then fewest small ones, then the lowest number.
    """
    org = lane_org(request.org_id)
    by_lane = {load.lane: load for load in snapshot.lanes}
    current = by_lane.get(request.current_lane) if request.current_lane is not None else None
    owned = [load for load in snapshot.lanes if lane_owner(snapshot, load.lane) == org]
    limit = max_lanes or max_lanes_per_org()
    if current is not None:
        owner = lane_owner(snapshot, current.lane)
        # An owned lane stays its org's even past a lowered limit; claiming one in place is a new lane for the org, within it.
        if owner == org or (owner is None and current.large == 0 and current.small == 0 and len(owned) < limit):
            return current.lane
    free = [load for load in owned if load.large == 0 and load.small == 0]
    # The hash lane first among equals: a connector from before the map has its queued events there.
    def first_free(lanes: list[LaneLoad]) -> int:
        return min(lanes, key=lambda load: (int(load.busy), load.lane != request.hash_lane, load.lane)).lane

    if free:
        return first_free(free)
    if len(owned) < limit:
        # A lane no org owns and no connector is on (the configured lanes of a new install) before a new one.
        unowned = [
            load for load in snapshot.lanes
            if lane_owner(snapshot, load.lane) is None and load.large == 0 and load.small == 0
        ]
        if unowned:
            return first_free(unowned)
        return snapshot.lane_count
    return min(owned, key=lambda load: (*_score(load), load.lane)).lane


def admin_lane_move_allowed(org_id: str | None, connector_id: str) -> bool:
    """Whether an administrator may move this connector. Never, in this edition."""
    return False


async def lane_pool_for_org(redis: RedisClient, org_id: str | None) -> str | None:
    """The pool of lanes this org's connectors are placed in. One pool, here.

    ``redis`` is the lane map's client, for an edition that keeps the answer
    there. Called while placing, so it should be one round trip at most.
    """
    return None
