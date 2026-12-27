"""Per-pool record-concurrency controller (pure: no I/O, no clock reads, no logging).

One ``PoolController`` per index pool decides how many records the pool may hold in flight. The
caller builds a ``PoolSignals`` every few seconds, calls ``step`` and applies the returned limit.
Nothing here talks to the registry, the gate or the consumer.

The law, first match wins (see ``PoolController._law``):

* Memory, storage and graph pressure cut the limit (hard: half, soft: three quarters), once per
  hold-off period, and never below the pool's pressure floor. Every cut sets a growth threshold:
  regrowth may pass it only one record at a time.
* A provider throttle cuts a quarter, once per congestion event (not again while the cut pool is still
  draining, for at most a minute). The resource policy does not halve an adaptive index pool on a throttle:
  this is the one reaction. After a throttle-free window the threshold is cleared and a pool below the highest
  limit it ran cleanly at probes back toward it in halving steps, stopping at the first throttle.
* The memory reservation ledger is the only reason records are released without pressure. The limit it allows is the
  records in flight plus the (negative) room, so one shortfall is taken off once however long the pool drains.
* When a signal is missing the controller does not decide: it returns ``Decision.defer`` and the
  resource policy's own grow branch raises the pool. The threshold is still exposed
  (``growth_threshold`` and ``cap_growth``) so that raise is capped the same way.
* Growth needs room in the ledger, a pool full of records, records that have landed, no cluster
  lease wait and a rate key that is short of work: a key whose bucket is not yet full (most
  batches wait for it) holds; a key that is short grows by the Little estimate until the bucket
  first binds and by one record after that. Growth is sized by the larger of the learned and the
  observed memory per declared record, at most half of the dynamic headroom a step.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

# Hold and growth reasons. The set is closed: the observability layer maps every one.
REASONS = frozenset(
    {
        "start",
        "grow",
        "mem_hard",
        "vector_store",
        "mem_soft",
        "write_pressure",
        "graph_wait",
        "rate_throttled",
        "ledger",
        "holdoff",
        "cooldown",
        "grow_hold",
        "cluster_lease",
        "draining",
        "supply",
        "ceiling",
        "landing",
        "rate_bound",
        "at_target",
        "window",
        "memory_target",
        "split_keys",
        "missing",
        "unknown",
    }
)

DEFAULT_ZERO_WAIT_THRESHOLD = 0.10
LEAD_PRIOR_SECONDS = 30.0
LEAD_PRIOR_RECORDS = 5
LEAD_WINDOW = 64
THROTTLE_EPISODE_SECONDS = 60.0
# A throttle-free stretch this long clears the growth threshold and records the limit as one the provider carries.
CLEAN_WINDOW_SECONDS = 30.0
PROBE_SHARE = 0.95
LEASE_WAIT_HOLD_SECONDS = 1.0
SUPPLY_UTILISATION = 0.9
SHARE_AT_TARGET = 0.97
LITTLE_MARGIN = 1.1
HEADROOM_STEP_FRACTION = 0.5
WRITE_RATIO_PRESSURE = 2.0


@dataclass(frozen=True, slots=True)
class PoolConfig:
    """Static shape of one pool: warm start, pressure floor and ceiling (all from the policy)."""

    initial: int
    floor: int
    ceiling: int


@dataclass(frozen=True, slots=True)
class ControllerConfig:
    mem_soft: float = 0.70
    mem_hard: float = 0.80
    period_seconds: float = 5.0
    # Share of zero-bucket-wait admissions in a period below which a key counts as bound.
    zero_wait_threshold: float = DEFAULT_ZERO_WAIT_THRESHOLD


@dataclass(frozen=True, slots=True)
class KeySignals:
    """What one rate-limited embedding key reports for the period (``limited=False``: nothing)."""

    limited: bool = True
    weight: float = 1.0  # share of the pool's records that use this key
    share: float | None = (
        None  # max(TPM share, RPM share) of the key target; None = unknown
    )
    admissions: int = 0  # batches admitted this period
    zero_wait_admissions: int = 0  # of those, granted with no bucket wait
    waiting_batches: int = 0  # batches waiting for the bucket right now
    capped: bool = False  # the embed window itself is the limit


@dataclass(frozen=True, slots=True)
class PoolSignals:
    now: float
    in_use: int
    # Memory per declared unit over the landed records, read only through ``memory_ratio.observed_ratio`` (never
    # unknown, never below the prior), and the warm-start records still landing (counted by identity, so refills that
    # land first cannot stand in for them). Required: there is no "cannot say".
    k_obs: float
    warm_unlanded: int
    keys: tuple[KeySignals, ...] = ()
    mem_raw: float | None = None  # fraction of the memory limit; None = unknown
    memory_incident: bool = False
    vector_store_unavailable: bool = False
    write_ratio: float | None = None
    write_errors: int = 0
    graph_wait_over: bool | None = False  # None: the graph store reports no pool figure
    throttles: int = 0
    room: int | None = None  # records the ledger still holds; None = unknown
    blocked_acquires: int = 0  # acquires that waited for a permit this period
    utilisation: float | None = None  # mean in_use / limit over the period
    lease_wait: float = 0.0  # seconds, max over the period
    cooling: bool = False  # a policy cooldown is running for this pool
    grow_hold: str | None = None  # a policy reason to hold growth (e.g. latency)
    new_leads: tuple[
        float, ...
    ] = ()  # admission -> embed-start seconds of records that landed
    dynamic_headroom: float | None = (
        None  # memory below the soft line, same unit as the next two
    )
    declared_per_record: float | None = None
    k_hat: float | None = None  # learned memory per declared memory
    unlanded: int = 0  # records admitted whose memory has not fully landed yet
    outstanding_gb: float = 0.0  # what those records are still expected to add, from the committed-memory ledger (this worker's)
    registry_limit: int | None = (
        None  # the limit now in the registry; the policy may have moved it
    )


@dataclass(frozen=True, slots=True)
class Decision:
    """``limit`` is what the pool should have. ``defer``: the controller has no opinion on raising
    this pool (a signal is missing); the resource policy's own grow branch decides, capped by
    ``cap_growth(controller.growth_threshold, ...)``."""

    limit: int
    reason: str
    defer: bool = False


@runtime_checkable
class RecordConcurrencyController(Protocol):
    """What the governor needs from a per-pool record-concurrency controller."""

    @property
    def limit(self) -> int: ...

    @property
    def reason(self) -> str: ...

    @property
    def growth_threshold(self) -> int | None: ...

    def step(self, signals: PoolSignals) -> Decision:
        """One tick: read the signals, return the limit the pool should now have and why."""

    def on_policy_shrink(self, now: float, before: int, after: int) -> None:
        """The resource policy shrank the pool from ``before`` to ``after`` at its own sample."""

    def commit(self, applied: int) -> None:
        """The limit that was actually written (never above ``limit``)."""

    def snapshot(self) -> object:
        """Everything ``step`` and the other calls can change, copied: what ``restore`` puts back."""

    def restore(self, state: object) -> None:
        """Put back what ``snapshot`` returned, so a tick that failed part-way leaves no trace."""


# Sizes a growth step in records from the dynamic memory headroom.
MemorySizer = Callable[["PoolSignals", int], int]


def policy_hold_reason(s: PoolSignals) -> str | None:
    """Reason the resource policy asks growth to wait (a running cooldown or its own grow hold)."""
    if s.cooling:
        return "cooldown"
    if s.grow_hold:
        return "grow_hold"
    return None


def memory_step_limit(s: PoolSignals, room: int) -> int:
    """Records the dynamic headroom allows in one growth step (the caller has checked it is known).

    Uses the larger of the learned and the observed memory per declared record. Memory that records
    admitted earlier have yet to land is reserved first (the committed-memory ledger's figure, ``outstanding_gb``); of what is
    left at most half is used, never more than the ledger ``room``."""
    headroom, declared = s.dynamic_headroom or 0.0, s.declared_per_record or 0.0
    if declared <= 0:
        return 0
    k_eff = max(s.k_hat or 1.0, s.k_obs, 1.0)
    per_record = k_eff * declared
    usable = headroom - max(0.0, s.outstanding_gb)
    return min(room, max(0, math.floor(HEADROOM_STEP_FRACTION * usable / per_record)))


def key_verdict(k: KeySignals, zero_wait_threshold: float) -> str:
    """``bound`` (most batches wait for the bucket), ``window``, ``at_target``, ``idle`` or ``short``."""
    idle = k.admissions == 0 and k.waiting_batches == 0
    if k.admissions > 0:
        bound = k.zero_wait_admissions / k.admissions < zero_wait_threshold
    else:
        bound = k.waiting_batches > 0
    if bound:
        return "bound"
    if idle:
        return "idle"
    if k.capped:
        return "window"
    if k.share is not None and k.share >= SHARE_AT_TARGET:
        return "at_target"
    return "short"


def little_target(limit: int, share: float) -> int:
    """First-step size before the bucket has bound: enough records for the target rate, at most twice."""
    return max(
        limit + 1,
        min(
            2 * limit,
            math.ceil(LITTLE_MARGIN * limit * SHARE_AT_TARGET / max(share, 1 / 16)),
        ),
    )


def cap_growth(threshold: int | None, current: int, proposed: int) -> int:
    """Past a threshold growth is one record at a time; below it growth may reach the threshold."""
    if threshold is None or proposed <= current:
        return proposed
    if current >= threshold:
        return current + 1
    return min(proposed, max(threshold, current + 1))


def p90(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[int(0.9 * (len(ordered) - 1))]


class _Engine:
    """The state and the law of one pool. Reachable only through the closures ``PoolController`` builds."""

    def __init__(
        self, config: PoolConfig, settings: ControllerConfig, memory_sizer: MemorySizer
    ) -> None:
        self._settings = settings
        self._memory_sizer = memory_sizer
        self._floor = min(config.floor, config.ceiling)
        self._ceiling = config.ceiling
        self._limit = max(self._floor, min(config.initial, config.ceiling))
        self._start = self._limit
        self._before = self._limit  # the limit when the current tick began
        self._reason = "start"
        self._holdoff = 0
        self._bound_once = False
        self._last_grow = -1e9
        self._prev_grow = -1e9
        self._grew = False
        self._lead_est = 0.0
        self._lead_samples: list[float] = []
        self._landed = 0
        self._threshold: int | None = None
        self._threshold_from_throttle = False
        self._lifted = False  # the last cut was a throttle and its threshold has been lifted: the pool may probe back
        self._last_cut_at = -1e9
        self._now = -1e9
        # Where the throttle-free stretch began (the first tick this pool is seen, or its last throttle), and where the current
        # limit began to hold (the same, or a change of the applied limit). None: no tick yet.
        self._clean_since: float | None = None
        self._held_since: float | None = None
        self._held_limit = 0
        self._good = (
            0  # the highest limit the provider carried through a throttle-free window
        )

    def limit(self) -> int:
        return self._limit

    def reason(self) -> str:
        return self._reason

    def growth_threshold(self) -> int | None:
        return self._threshold

    def snapshot(self) -> dict[str, object]:
        state = dict(vars(self))
        state["_lead_samples"] = list(self._lead_samples)  # the only container the engine mutates in place
        return state

    def restore(self, state: dict[str, object]) -> None:
        vars(self).clear()
        vars(self).update(state)
        self._lead_samples = list(self._lead_samples)

    def on_policy_shrink(self, now: float, before: int, after: int) -> None:
        self._limit = min(self._limit, max(self._floor, after))
        self._holdoff = max(self._holdoff, 2)
        self._bound_once = False
        self._threshold = self._limit
        self._threshold_from_throttle = False
        self._lifted = False
        self._last_cut_at = now

    def commit(self, applied: int) -> None:
        applied = max(self._floor, applied)
        if applied >= self._limit:
            return
        self._limit = applied
        # A raise the policy refused outright is undone. One it applied in part stays a raise: those records
        # have to land before the next one, exactly as for a full raise.
        if self._grew and applied <= self._before:
            self._last_grow = self._prev_grow
            self._grew = False
            self._reason = "memory_target"

    def step(self, signals: PoolSignals) -> Decision:
        self._grew = False
        self._now = signals.now
        if signals.registry_limit is not None:
            registry = max(self._floor, min(self._ceiling, signals.registry_limit))
            self._limit = registry
        self._note_clean_window(signals)
        self._before = self._limit
        self._ingest_leads(signals)
        defer = self._law(signals)
        return Decision(self._limit, self._reason, defer)

    # ----- the law -----------------------------------------------------------------------
    def _cut(self, value: int, reason: str, holdoff: int) -> None:
        self._limit = min(self._limit, max(self._floor, value))
        self._reason = reason
        self._holdoff = max(self._holdoff, holdoff)
        self._bound_once = False
        self._threshold = self._limit
        self._threshold_from_throttle = reason == "rate_throttled"
        self._lifted = False
        self._last_cut_at = self._now

    def _cut_once(self, value: int, reason: str, holdoff: int) -> None:
        if self._holdoff == 0:
            self._cut(value, reason, holdoff)
        else:
            self._holdoff -= 1
            self._reason = reason

    def _note_clean_window(self, s: PoolSignals) -> None:
        """A throttle-free stretch clears the growth threshold, and a limit that has itself held through a whole stretch is one the
        provider carries.

        Both are counted from the first tick this pool is seen. A throttle restarts both; a change of the applied limit restarts the
        second, so a limit is credited only after it has run a whole window, while a pool growing back one record at a time still
        reaches the end of the first."""
        if self._clean_since is None or self._held_since is None:
            self._clean_since = self._held_since = s.now
            self._held_limit = self._limit
        elif self._limit != self._held_limit:
            self._held_since, self._held_limit = s.now, self._limit
        if s.throttles:
            if s.now - self._clean_since >= CLEAN_WINDOW_SECONDS and self._good:
                # a new event hit the pool while it probed: that limit is as high as it should aim again
                self._good = min(self._good, self._limit)
            self._clean_since = self._held_since = s.now
        elif s.now - self._clean_since >= CLEAN_WINDOW_SECONDS:
            if s.now - self._held_since >= CLEAN_WINDOW_SECONDS:
                self._good = max(self._good, self._limit)
            if self._threshold_from_throttle and self._probe_target() > self._limit:
                # Back from a throttled stretch: the threshold that held regrowth to one record at a time now lets it
                # back up to just under the highest limit the provider carried, and one record at a time past that.
                self._threshold = self._probe_target()
                self._threshold_from_throttle = False
                self._lifted = True

    def _ingest_leads(self, s: PoolSignals) -> None:
        if s.new_leads:
            self._lead_samples = (self._lead_samples + list(s.new_leads))[-LEAD_WINDOW:]
            self._landed += len(s.new_leads)
            q = p90(self._lead_samples)
            self._lead_est = (
                q if self._landed >= LEAD_PRIOR_RECORDS else max(q, LEAD_PRIOR_SECONDS)
            )
        elif self._landed < LEAD_PRIOR_RECORDS:
            self._lead_est = max(self._lead_est, LEAD_PRIOR_SECONDS)

    def _pressure(self, s: PoolSignals) -> bool:
        """Pressure cuts and the throttle note. True when the tick is decided."""
        cfg, mem = self._settings, s.mem_raw
        hard_mem = mem is not None and mem >= cfg.mem_hard
        if hard_mem or s.memory_incident or s.vector_store_unavailable:
            reason = (
                "vector_store"
                if s.vector_store_unavailable and not hard_mem
                else "mem_hard"
            )
            self._cut_once(self._limit // 2, reason, 4)
            return True
        soft = None
        if mem is not None and mem >= cfg.mem_soft:
            soft = "mem_soft"
        elif (
            s.write_ratio is not None and s.write_ratio > WRITE_RATIO_PRESSURE
        ) or s.write_errors > 0:
            soft = "write_pressure"
        elif s.graph_wait_over:
            soft = "graph_wait"
        if soft:
            self._cut_once(math.floor(0.75 * self._limit), soft, 2)
            return True
        if s.throttles:
            self._on_throttle(s)
            return True
        return False

    def _on_throttle(self, s: PoolSignals) -> None:
        """One cut per congestion event. A cut does not lower the load until the records in flight finish, so
        throttles keep arriving for the same event while the pool drains: no further cut while it is above its limit,
        for at most one episode."""
        draining = s.in_use > self._limit
        if draining and s.now - self._last_cut_at < THROTTLE_EPISODE_SECONDS:
            self._reason = "rate_throttled"
            self._holdoff = max(0, self._holdoff - 1)
            return
        self._cut_once(math.floor(0.75 * self._limit), "rate_throttled", 2)
        self._bound_once = True  # the provider's limit is known to bind: past the carried level, one record at a time

    def _law(self, s: PoolSignals) -> bool:
        """Decide the tick; returns True when the decision is deferred to the policy."""
        if self._pressure(s):
            return False
        room, limit = s.room, self._limit
        if room is not None and room < 0:  # ledger over-committed: the only release
            # ``room`` is counted on the records in flight. While the pool drains to an earlier cut they are more than the limit, and
            # taking the same shortfall off the lowered limit again every tick would walk it down to the floor.
            fits = max(limit, s.in_use) + room
            if fits < limit:
                self._cut(max(math.floor(0.75 * limit), fits), "ledger", 0)
            else:
                self._reason = "draining"
            return False
        if self._holdoff > 0:
            self._holdoff -= 1
            self._reason = "holdoff"
            return False
        keys = [k for k in s.keys if k.limited and k.share is not None]
        weight = sum(k.weight for k in s.keys) or 1.0
        if s.mem_raw is None:
            self._reason = "unknown"
            return True
        if (
            room is None
            or s.dynamic_headroom is None
            or not s.declared_per_record
            or s.graph_wait_over is None
            or sum(k.weight for k in keys) * 2 <= weight
        ):
            self._reason = "missing"
            return True
        hold = self._growth_hold(s, room)
        if hold:
            self._reason = hold
            return False
        return self._limited(s, keys, room)

    def _growth_hold(self, s: PoolSignals, room: int) -> str | None:
        """Why growth must wait this tick, or None."""
        limit = self._limit
        hold = policy_hold_reason(s)
        if hold:
            return hold
        if s.lease_wait > LEASE_WAIT_HOLD_SECONDS:
            return "cluster_lease"
        if s.in_use > limit:
            return "draining"
        if s.in_use < limit and not (
            s.blocked_acquires > 0 or (s.utilisation or 0.0) >= SUPPLY_UTILISATION
        ):
            return "supply"
        if room <= 0:
            return "ledger"
        # An out-of-memory kill cannot be undone: until the pool has grown once, nothing grows while a warm-start
        # record is still landing its memory, so the first step is sized from a reading that includes all of them.
        if s.warm_unlanded:
            return "landing"
        # Nothing in the pool has landed its memory yet (warm start, or every record is a refill): there is no reading
        # to size a step on, whatever the ratio's prior says (not when probing back to a level the pool already carried).
        if s.in_use > 0 and s.unlanded >= s.in_use and not self._probing():
            return "landing"
        # Back from a provider throttle toward a limit the pool carried before it: memory is not what cut it, so only the
        # provider's recovery is being waited for. After any memory or ledger cut the lead wait always applies.
        wait = (
            self._settings.period_seconds
            if self._probing()
            else max(self._settings.period_seconds, self._lead_est)
        )
        if s.now - self._last_grow < wait:
            return "landing"
        return None

    def _probe_target(self) -> int:
        """Where a recovering pool aims: just under the highest limit the provider carried, so a pool that sits at the
        provider's limit does not walk into it again at once."""
        return math.floor(PROBE_SHARE * self._good)

    def _probing(self) -> bool:
        """The pool is back from a throttled stretch (never after a memory or ledger cut: those cut because the memory
        could not be carried) and below the highest limit it ran cleanly at."""
        return self._lifted and self._probe_target() > self._limit

    def _limited(self, s: PoolSignals, keys: list[KeySignals], room: int) -> bool:
        """Limited keys: hold while the bucket binds, grow while the work is short. True: defer to the policy."""
        limit = self._limit
        weight = {
            "bound": 0.0,
            "window": 0.0,
            "at_target": 0.0,
            "idle": 0.0,
            "short": 0.0,
        }
        short_share = 0.0
        for k in keys:
            v = key_verdict(k, self._settings.zero_wait_threshold)
            weight[v] += k.weight
            if v == "short":
                short_share += k.weight * (k.share or 0.0)
        total = sum(k.weight for k in keys)
        if weight["short"] * 2 <= total:
            for name, reason in (
                ("bound", "rate_bound"),
                ("window", "window"),
                ("at_target", "at_target"),
                ("idle", "supply"),
            ):
                if weight[name] * 2 > total:
                    self._bound_once = self._bound_once or name == "bound"
                    self._reason = reason
                    return False
            self._reason = "split_keys"
            return False
        room = min(room, self._memory_sizer(s, room))
        new = (
            limit + 1
            if self._bound_once
            else little_target(limit, short_share / weight["short"])
        )
        if self._probing():
            # Back from a throttled stretch: probe toward the highest limit the provider carried, halving the gap,
            # until the first throttle (which cuts and sets the threshold again).
            target = self._probe_target()
            new = max(new, min(target, limit + math.ceil((target - limit) / 2)))
        new = min(cap_growth(self._threshold, limit, new), limit + room, self._ceiling)
        if new <= limit:
            self._reason = "ceiling" if limit >= self._ceiling else "ledger"
            return False
        self._prev_grow, self._last_grow = self._last_grow, s.now
        self._limit = new
        self._reason = "grow"
        self._grew = True
        return False


class PoolController:
    """The controller for one pool, behind the ``RecordConcurrencyController`` protocol.

    It holds no state of its own: the engine lives in the closures built here, so the only way to drive or read
    it is the protocol (``limit``, ``reason``, ``growth_threshold``, ``step``, ``on_policy_shrink``, ``commit``)."""

    __slots__ = (
        "_commit",
        "_growth_threshold",
        "_limit",
        "_on_policy_shrink",
        "_reason",
        "_restore",
        "_snapshot",
        "_step",
    )

    def __init__(
        self,
        config: PoolConfig,
        settings: ControllerConfig | None = None,
        memory_sizer: MemorySizer = memory_step_limit,
    ) -> None:
        engine = _Engine(config, settings or ControllerConfig(), memory_sizer)
        self._limit = lambda: engine.limit()
        self._reason = lambda: engine.reason()
        self._growth_threshold = lambda: engine.growth_threshold()
        self._step = lambda signals: engine.step(signals)
        self._on_policy_shrink = lambda now, before, after: engine.on_policy_shrink(
            now, before, after
        )
        self._commit = lambda applied: engine.commit(applied)
        self._snapshot = lambda: engine.snapshot()
        self._restore = lambda state: engine.restore(state)

    @property
    def limit(self) -> int:
        return self._limit()

    @property
    def reason(self) -> str:
        return self._reason()

    @property
    def growth_threshold(self) -> int | None:
        return self._growth_threshold()

    def step(self, signals: PoolSignals) -> Decision:
        return self._step(signals)

    def on_policy_shrink(self, now: float, before: int, after: int) -> None:
        self._on_policy_shrink(now, before, after)

    def commit(self, applied: int) -> None:
        self._commit(applied)

    def snapshot(self) -> object:
        return self._snapshot()

    def restore(self, state: object) -> None:
        self._restore(state)
