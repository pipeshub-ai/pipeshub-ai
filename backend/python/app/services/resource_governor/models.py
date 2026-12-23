"""Frozen value types shared across the resource governor package.

Kept dependency-free (stdlib only) so ``policy.py`` can stay pure and every
other module in this package can import from here without cycles.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping


class Pool(StrEnum):
    """Admission pools governed independently by the ResourceGovernor.

    The index pools are split by tier for the same reason the parse pools
    are, one stage further up. An index permit is held for a record's whole
    lifetime — including the time it spends *queued* for a parse slot — so a
    single shared pool lets the slow tier set the throughput of the fast one:
    a bulk PDF upload fills every index permit with records waiting on the
    handful of heavy-parse slots, and Jira/Confluence records that would
    finish in seconds never get admitted at all.
    """

    INDEX_HEAVY = "index_heavy"
    INDEX_LIGHT = "index_light"
    HEAVY_PARSE = "heavy_parse"
    LIGHT_PARSE = "light_parse"


class LimitRule(StrEnum):
    """Which rule last set, or held, a pool's adaptive limit (policy._next_pool_limit).

    Read-only observability, except that ``policy.growth_hold`` names the rules under which the record-concurrency controller
    holds an index pool's growth with the policy.
    """

    START = "start"
    MEM_HARD = "mem_hard"
    MEM_SOFT = "mem_soft"
    CPU = "cpu"
    DOWNSTREAM = "downstream"
    MEM_TARGET = "mem_target"
    MEM_INCIDENT = "mem_incident"
    COOLDOWN = "cooldown"
    PRESSURE_UNKNOWN = "pressure_unknown"
    GROW_BAND = "grow_band"
    CONFIRMING = "confirming"
    DOWNSTREAM_HOLDOFF = "downstream_holdoff"
    HOST_YIELD = "host_yield"
    YIELD_HOLDOFF = "yield_holdoff"
    LATENCY_HOLD = "latency_hold"
    NO_DEMAND = "no_demand"
    RESOURCE_DELTA = "resource_delta"
    GROW = "grow"
    RECORD_CONTROL = "record_control"
    AT_CEILING = "at_ceiling"
    COLLAPSED = "collapsed"


class ParseTier(StrEnum):
    """Which parse pool a document's format routes to."""

    HEAVY = "heavy"
    LIGHT = "light"


@dataclass(frozen=True)
class ResourceSnapshot:
    """A single point-in-time read of host/cgroup resources.

    Any field the probe chain could not determine is ``None`` — callers must
    treat unknown as "assume nothing is provable", never as zero. See plan
    section 5 for the cross-platform probe chain that produces this.
    """

    cpu_quota: float
    cpu_utilisation: float | None
    cpu_throttled_ratio: float | None
    cpu_pressure: float | None
    mem_limit_bytes: int | None
    mem_working_set_bytes: int | None
    source: str
    mem_working_set_raw_bytes: int | None = None
    """Working set as read from cgroup/proc, before baseline subtraction —
    kept alongside the (possibly baseline-adjusted) ``mem_working_set_bytes``
    purely for observability/logging (plan: "Fix 1 — Baseline Memory
    Reservation"). Defaults to ``None`` so callers/tests built before this
    field existed keep working unchanged."""
    mem_host_short_bytes: int | None = None
    """Bytes added to both working sets because the machine had less memory
    available than the cgroup's own headroom: the container's limit is larger
    than what its host can still give it. ``None`` or 0 when the cgroup's
    headroom fits in the host's ``MemAvailable``."""
    mem_baseline_bytes: int | None = None
    """Bytes subtracted from the raw working set before it became
    ``mem_working_set_bytes`` — the probe's estimate of co-located idle
    memory (e.g. a sibling Docling process's model weights) that isn't
    driven by this pool's own workload. ``None`` means no adjustment was
    applied (baseline still calibrating, or none configured)."""

    @property
    def mem_usable_bytes(self) -> int | None:
        """The limit less the baseline: memory this workload can actually
        grow into, and the denominator ``mem_pressure`` divides by."""
        if self.mem_limit_bytes is None or self.mem_limit_bytes <= 0:
            return None
        usable = self.mem_limit_bytes - (self.mem_baseline_bytes or 0)
        return usable if usable > 0 else None

    @property
    def mem_pressure(self) -> float | None:
        """Fraction of the memory available to this workload currently in
        use, or ``None`` if either the limit or the working set is unknown.

        Both sides of the ratio exclude the baseline, so a genuinely full
        cgroup still reads 1.0. Dividing the baseline-adjusted working set
        by the *raw* limit would cap the achievable reading at
        ``1 - baseline / limit``; with the multi-GB baseline of an
        all-in-one container that ceiling falls below MEM_SOFT, and no
        amount of real pressure could ever trip the brake before the kernel
        OOM-kills the container.

        Governs *growth* only. Because the baseline is credited to both
        sides, this reads lower than the cgroup's true occupancy, so the
        shrink brake reads ``mem_pressure_raw`` instead — see
        ``policy._next_pool_limit``.
        """
        if self.mem_working_set_bytes is None:
            return None
        usable = self.mem_usable_bytes
        if usable is None:
            if self.mem_limit_bytes is None or self.mem_limit_bytes <= 0:
                return None
            # A baseline swallowing the whole limit leaves no headroom to
            # reason about. Report the raw ratio (~1.0) rather than the
            # adjusted one (~0.0), which would read as idle and invite
            # growth into a cgroup that is already full.
            raw = self.mem_working_set_raw_bytes
            return (raw if raw is not None else self.mem_working_set_bytes) / self.mem_limit_bytes
        return self.mem_working_set_bytes / usable

    @property
    def mem_pressure_raw(self) -> float | None:
        """Fraction of the cgroup limit in use with no baseline credited —
        the occupancy the kernel OOM killer actually acts on.

        Always greater than or equal to ``mem_pressure``, and the gap widens
        with the baseline: crediting 3GiB of a 12GiB container reports 70%
        pressure only once the cgroup is genuinely 78% full. Growth needs
        that credit (otherwise a co-located service's idle footprint pins
        every pool at its floor forever), but a shrink decision must not
        inherit it — the container has to be able to brake while there is
        still headroom left to brake into.
        """
        if self.mem_limit_bytes is None or self.mem_limit_bytes <= 0:
            return None
        # Pre-baseline callers/tests leave the raw field unset, in which case
        # mem_working_set_bytes is itself unadjusted (mirrors
        # policy._free_memory_gb).
        resident = self.mem_working_set_raw_bytes
        if resident is None:
            resident = self.mem_working_set_bytes
        if resident is None:
            return None
        return resident / self.mem_limit_bytes

    @property
    def mem_own_bytes(self) -> int | None:
        """What this cgroup itself holds: the raw working set without the host's
        shortfall (``mem_host_short_bytes``). The shortfall is room the host
        cannot give now, not memory this process allocated: brakes and room
        read the full raw figure, but anything learned from the reading (the
        idle footprint, what a record costs) reads this one, or a busy host
        would be remembered as this process's memory after it recovers."""
        resident = self.mem_working_set_raw_bytes
        if resident is None:
            resident = self.mem_working_set_bytes
        if resident is None:
            return None
        return max(0, resident - (self.mem_host_short_bytes or 0))


@dataclass(frozen=True)
class Ceilings:
    """Derived upper bounds, resolved once at startup (policy.resolve_ceilings).

    ``light`` gets more slots per CPU than ``heavy``: a light parse is
    milliseconds of CPU on a few KB and must not be limited to what a
    Docling conversion costs.

    ``index_heavy`` / ``index_light`` bound the active pipeline per tier —
    how many records of that tier may be in flight at once, from download
    through vector upsert. They are split for the same reason the parse
    ceilings are: an index permit is held across the whole pipeline, so one
    shared budget would let a queue of Docling PDFs consume every permit and
    starve records that finish in seconds (see ``Pool``).
    """

    heavy: int
    light: int
    index_heavy: int
    index_light: int

    @property
    def index(self) -> int:
        """Total in-flight record budget across both tiers.

        The figure operators reason about (and what ``MAX_CONCURRENT_INDEXING``
        caps), since it is what bounds memory and downstream fan-out; the
        per-tier split only decides who may claim it.
        """
        return self.index_heavy + self.index_light


@dataclass(frozen=True)
class Limits:
    """Current effective limit per pool.

    Value type: treated as immutable everywhere in this package. Use
    ``with_update`` to derive a new instance rather than mutating ``values``.
    """

    values: Mapping[Pool, int]

    def get(self, pool: Pool) -> int:
        return self.values[pool]

    def with_update(self, pool: Pool, value: int) -> "Limits":
        updated = dict(self.values)
        updated[pool] = value
        return Limits(values=updated)


@dataclass(frozen=True)
class PoolDemand:
    """Demand accumulated by an ``AdmissionGate`` over one sample interval.

    Built from running totals folded on every acquire/release rather than a
    point sample — see plan section 4.1. ``blocked_acquires`` alone proves
    demand existed even if it had fully drained before the next sample, and
    ``permit_seconds`` gives a true mean occupancy immune to short hold
    times (thousands of millisecond-scale Jira/Confluence block parses would
    otherwise be invisible to a periodic sampler).
    """

    permit_seconds: float = 0.0
    blocked_acquires: int = 0
    total_wait_seconds: float = 0.0
    completions: int = 0
    max_in_use: int = 0
    rate_limited_acquires: int = 0
    """Acquires denied purely by a ``StartRateLimiter`` while capacity was
    otherwise free — the diagnostic signal that separates "genuinely at the
    concurrency limit" from "throttled by the burst smoother regardless of
    limit" (see gate.py ``AdmissionGate._try_admit``)."""
    hold_seconds_by_sample: tuple[tuple[float, ...], ...] = ()
    """Reported permit hold times, one tuple per sample interval, oldest
    first; the last is this interval's. The index pools report them; see
    policy ``_typical_hold`` for how the latency hold reads them."""

    @staticmethod
    def empty() -> "PoolDemand":
        return PoolDemand()

    def utilisation(self, limit: int, interval: float) -> float:
        """Mean occupancy over the interval, immune to hold time."""
        if limit <= 0 or interval <= 0:
            return 0.0
        return min(1.0, self.permit_seconds / (limit * interval))

    def has_demand(self, limit: int, interval: float, *, threshold: float = 0.7) -> bool:
        """Whether this pool showed real contention during the interval."""
        return self.blocked_acquires > 0 or self.utilisation(limit, interval) >= threshold


@dataclass(frozen=True)
class PoolState:
    """Controller memory for one pool, carried between samples.

    ``in_slow_start``/``slow_start_step`` implement TCP-slow-start-inspired
    exponential ramp for count pools (policy.py ``_growth_step``): the step
    doubles on every grow whose resource impact was small, reaching a
    ceiling of e.g. 1000 in ~10 intervals instead of ~1000. Any shrink resets
    both fields so recovery after a pressure incident is exponential too,
    not the linear +1/interval a fresh floor start would otherwise take.

    ``prev_grow_mem_pressure``/``prev_grow_cpu_utilisation`` are the
    resource snapshot recorded at the *previous* grow step — the baseline
    ``_growth_step`` diffs against to size the *next* step (plan section 4,
    "resource-delta probing").

    Carried for every pool.
    """

    healthy_streak: int = 0
    cooldown_until: float = 0.0
    in_slow_start: bool = True
    # A pool that began narrow because the container was already full (policy.start_state): its growth stays linear until a
    # sample really shrinks it. A hold at its floor, where nothing is shrunk, does not re-arm slow start.
    linear_start: bool = False
    slow_start_step: int = 1
    prev_grow_mem_pressure: float | None = None
    prev_grow_cpu_utilisation: float | None = None
    # Index pools only (policy.py "downstream brake"). ``hold_ewma`` is the
    # smoothed mean time a permit is held; ``hold_baseline`` its low-water
    # mark, drifting slowly upward so a genuinely slower workload becomes the
    # new normal instead of holding growth forever. ``downstream_holdoff`` is
    # how many clean samples (no downstream symptoms) growth still has to
    # wait for after a downstream-caused shrink.
    hold_ewma: float | None = None
    hold_baseline: float | None = None
    downstream_holdoff: int = 0
    # Heavy parse and the index pools: how many samples without the code
    # sandbox's yield signal growth still has to wait for after it shrank them.
    yield_holdoff: int = 0
    # The holdoff the last yield set, and when it last ran out: a yield that
    # comes back soon after growth resumed makes heavy parse's next one longer.
    yield_holdoff_set: int = 0
    yield_released_at: float | None = None
    # Observability only (see LimitRule): the rule that produced or held the
    # current limit, since when (the controller clock), what started each
    # cooldown that is still open (``(cause, expiry)`` pairs, one per cause, so
    # a later shrink with a shorter window cannot rename a longer one), and
    # which services the last downstream shrink named.
    rule: LimitRule = LimitRule.START
    rule_since: float | None = None
    cooldown_causes: tuple[tuple[str, float], ...] = ()
    rule_services: tuple[str, ...] = ()

    def active_cooldown_cause(self, now: float) -> str | None:
        """The cause whose cooldown window ends last and is still open at *now* (the later-listed on a tie)."""
        best: str | None = None
        best_until = now
        for cause, until in self.cooldown_causes:
            if until > now and until >= best_until:
                best, best_until = cause, until
        return best

    def active_services(self, now: float) -> tuple[str, ...]:
        """The services to report at *now*: only while a downstream restriction (its rule, its hold-off or
        its cooldown) is in force, never for a pool that has since grown or holds for another reason."""
        downstream = self.rule in (LimitRule.DOWNSTREAM, LimitRule.DOWNSTREAM_HOLDOFF) or any(
            cause == "downstream" and until > now for cause, until in self.cooldown_causes
        )
        return self.rule_services if downstream else ()


def merge_cooldown_causes(
    existing: tuple[tuple[str, float], ...], fired: tuple[tuple[str, float], ...], now: float
) -> tuple[tuple[str, float], ...]:
    """*existing* without the windows already closed at *now*, plus *fired* (a cause keeps its later expiry).

    A cause that fires again moves to the end, so among causes that end together the latest to fire is named.
    """
    kept = {cause: until for cause, until in existing if until > now}
    for cause, until in fired:
        kept[cause] = max(until, kept.pop(cause, 0.0))
    return tuple(kept.items())


@dataclass(frozen=True)
class ControllerState:
    """All ``PoolState``, keyed by pool.

    Value type: replaced wholesale by ``policy.next_limits`` every sample,
    never mutated in place.
    """

    pools: Mapping[Pool, PoolState]

    @staticmethod
    def initial() -> "ControllerState":
        return ControllerState(pools={pool: PoolState() for pool in Pool})

    def get(self, pool: Pool) -> PoolState:
        return self.pools.get(pool, PoolState())

    def with_update(self, pool: Pool, state: PoolState) -> "ControllerState":
        updated = dict(self.pools)
        updated[pool] = state
        return ControllerState(pools=updated)
