"""Wires the record-concurrency controller (``record_concurrency``) to the signals it reads and to the resource governor.

``RecordTick`` is what the governor runs every few seconds when record concurrency is adaptive. It owns one controller per index
pool and turns what the sources report (``SignalSource`` snapshots, differenced per period) and what the policy last decided
(``PolicyRead``) into ``PoolSignals``; it returns the limits to write. It never touches the registry or a gate itself: the governor
applies the result under its state lock, which keeps one writer per pool.

Who raises an index pool, at any time, is exactly one of two:

* the tick, for a pool whose signals are all present (``owned``): the written limit is ``min(controller limit, the policy's memory
  target)``, and only outside the policy's cooldowns;
* the resource policy's own grow branch, for a pool the controller defers (a missing signal), with the controller's throttle
  threshold as the only addition (``cap_policy_raise``).

The policy keeps every shrink in both cases.
"""
from __future__ import annotations

import contextlib
import enum
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.services.resource_governor.committed_memory import (
    CommittedMemory,
    NoCommittedMemory,
)
from app.services.resource_governor.memory_ratio import PRIOR_RATIO, admitted_since_last
from app.services.resource_governor.models import Pool
from app.services.resource_governor.policy import SERVICE_POOL, growth_hold
from app.services.resource_governor.record_concurrency import (
    ControllerConfig,
    Decision,
    KeySignals,
    PoolConfig,
    PoolController,
    PoolSignals,
    RecordConcurrencyController,
    cap_growth,
)
from app.services.resource_governor.record_memory import (
    DeclaredMemoryReader,
    MemoryFigures,
    MemoryReader,
    MemorySample,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from collections.abc import Set as AbstractSet

    from app.services.llm_gateway.embed_window import KeysReading
    from app.services.resource_governor.feedback import FeedbackSnapshot, FeedbackWindow
    from app.services.resource_governor.gate import GateLoad
    from app.services.resource_governor.models import ControllerState, ResourceSnapshot
    from app.services.resource_governor.signals import (
        LeadReading,
        LeaseWaitReading,
        SignalSource,
        VectorWriteReading,
    )

RECORD_POOLS = (Pool.INDEX_HEAVY, Pool.INDEX_LIGHT)
TICK_SECONDS = 5.0
TICK_JITTER_SECONDS = 0.5
#: Consecutive failed ticks after which the process falls back to static limits for the rest of its life.
MAX_FAILED_TICKS = 3
#: A mean wait for a graph connection above this, over a period, is pressure on the graph pool.
GRAPH_POOL_WAIT_OVER_S = 0.5
MODE_ENV = "INDEXING_RECORD_CONCURRENCY"


class RecordMode(enum.StrEnum):
    STATIC = "static"
    ADAPTIVE = "adaptive"


def resolve_record_mode(env_index: int | None, raw: str | None = None) -> RecordMode:
    """The mode a process runs in.

    ``raw`` is ``INDEXING_RECORD_CONCURRENCY`` (read from the environment when not given). An explicit ``adaptive`` or ``static`` wins.
    Without it, an operator who set ``MAX_CONCURRENT_INDEXING`` keeps exactly the limits they have today (``static``); everyone else
    gets ``adaptive``. An unknown value is read as unset.
    """
    value = (os.environ.get(MODE_ENV, "") if raw is None else raw).strip().lower()
    if value in {m.value for m in RecordMode}:
        return RecordMode(value)
    return RecordMode.STATIC if env_index else RecordMode.ADAPTIVE


@dataclass(frozen=True)
class RecordSources:
    """The signal sources a tick reads. ``leases`` are added as consumers come up (``RecordTick.watch_lease_wait``)."""

    keys: SignalSource[KeysReading]
    lead: SignalSource[LeadReading]
    writes: SignalSource[VectorWriteReading]
    feedback: SignalSource[FeedbackSnapshot]


@dataclass(frozen=True)
class PolicyRead:
    """What the resource policy last decided, as the tick reads it (taken under the governor's state lock after every sample)."""

    snapshot: ResourceSnapshot
    state: ControllerState
    memory_targets: Mapping[Pool, int]
    at: float = 0.0  # governor clock when the policy decided; the tick does not use a reading older than one policy sample


@dataclass(frozen=True)
class TickResult:
    """``limits``: what to write for each pool the tick owns (already ``min`` with the policy's memory target). ``reasons``: why, per pool.
    ``memory``: the figures each pool was sized by, for the log."""

    limits: Mapping[Pool, int]
    reasons: Mapping[Pool, str]
    deferred: frozenset[Pool]
    memory: Mapping[Pool, MemoryFigures] = field(default_factory=dict)


@dataclass
class _Previous:
    at: float | None = None
    loads: dict[Pool, GateLoad] = field(default_factory=dict)
    admissions: dict[str, tuple[int, int]] = field(default_factory=dict)
    throttles: dict[Pool, int] = field(default_factory=dict)  # per pool: the throttles its own records can cause, cumulative
    answered: dict[Pool, int] = field(default_factory=dict)  # per pool: throttles the policy already answered that the tick has not differenced yet
    owed: dict[Pool, int] = field(default_factory=dict)  # per pool: records admitted since the memory reader last saw a policy sample
    writes_errors: int = 0
    lead_total: int = 0
    graph: tuple[int, float] | None = None


_GIB = 1024 ** 3


class RecordTick:
    """Per-process record-concurrency control for the index pools; see the module docstring for the contract.

    Not thread-safe: the governor calls it from its tick under its state lock.
    """

    def __init__(
        self, sources: RecordSources, configs: Mapping[Pool, PoolConfig], *, settings: ControllerConfig | None = None,
        controllers: Mapping[Pool, RecordConcurrencyController] | None = None, memory: MemoryReader | None = None,
        committed: CommittedMemory | None = None,
    ) -> None:
        self._sources = sources
        # The one figure for memory admitted records have yet to add: the reader and the step limit both read the ledger's.
        self._committed: CommittedMemory = committed if committed is not None else NoCommittedMemory()
        self._memory: MemoryReader = memory if memory is not None else DeclaredMemoryReader(self._committed)
        self._leases: list[SignalSource[LeaseWaitReading | None]] = []
        self._controllers: dict[Pool, RecordConcurrencyController] = dict(controllers) if controllers is not None else {
            pool: PoolController(configs[pool], settings or ControllerConfig()) for pool in RECORD_POOLS
        }
        self._previous = _Previous()
        self._owned: frozenset[Pool] = frozenset()
        self._reasons: dict[Pool, str] = dict.fromkeys(RECORD_POOLS, "start")
        self._failures = 0
        self._differenced: set[Pool] = set()
        self._fallen_back = False
        self._lead_seconds = 0.0

    # -- state the governor reads ---------------------------------------------------------------------------------------
    @property
    def active(self) -> bool:
        """False once the process has fallen back to static limits."""
        return not self._fallen_back

    @property
    def owned(self) -> frozenset[Pool]:
        """The pools the tick raises now: the policy must not grow them."""
        return self._owned

    @property
    def reasons(self) -> Mapping[Pool, str]:
        return dict(self._reasons)

    @property
    def lead_seconds(self) -> float:
        return self._lead_seconds

    def limit(self, pool: Pool) -> int:
        return self._controllers[pool].limit

    def defer_all(self) -> None:
        """The policy's reading is stale or missing: the tick owns no pool, so the policy raises them all until a fresh reading."""
        self._owned = frozenset()
        self._differenced.clear()  # a stale reading: the tick is not answering throttles, the policy must

    def watch_lease_wait(self, source: SignalSource[LeaseWaitReading | None]) -> Callable[[], None]:
        """Add a consumer's lease-wait source (``None`` readings mean the consumer measures nothing and are ignored).

        Returns the call that removes it again; a consumer that goes away must make it, or its oldest waiting record would keep
        holding growth."""
        self._leases.append(source)

        def unwatch() -> None:
            with contextlib.suppress(ValueError):
                self._leases.remove(source)

        return unwatch

    def note_policy_answered(self, window: FeedbackWindow, pools: AbstractSet[Pool]) -> None:
        """The policy answered the throttles of *window* for *pools* (it was not left to the tick): the tick must not answer them a second time
        when its next step differences them in."""
        for pool in pools:
            count = sum(n for name, n in window.throttles.items() if SERVICE_POOL.get(name, pool) is pool)
            if count:
                self._previous.answered[pool] = self._previous.answered.get(pool, 0) + count

    def observe_policy_sample(self, sample: MemorySample) -> None:
        """The policy sampled: show the memory reader what the sample saw (once per policy sample). That sample accounts for the records
        admitted before it, so none of them is owed to the reader any more."""
        self._memory.observe(sample)
        self._previous.owed.clear()

    def take_throttle_ownership(self) -> frozenset[Pool]:
        """The pools whose throttles this tick answers: those it completed a differenced step for since the last call (the first step of
        a pool only takes a baseline and does not count). Call once per policy sample; the policy then leaves those throttles to the tick.
        Nothing after a fallback to static limits, or while the policy's reading is stale: the policy reacts then."""
        taken = frozenset() if self._fallen_back else frozenset(self._differenced)
        self._differenced.clear()
        return taken

    # -- failure policy -------------------------------------------------------------------------------------------------
    def tick_failed(self) -> bool:
        """Count a failed tick. True when this one was the last allowed: the process is now static for its life."""
        self._failures += 1
        if self._failures >= MAX_FAILED_TICKS and not self._fallen_back:
            self._fallen_back = True
            self._owned = frozenset()
            self._differenced.clear()
            return True
        return False

    def tick_succeeded(self) -> None:
        self._failures = 0

    # -- the policy's side ----------------------------------------------------------------------------------------------
    def note_policy_sample(self, pool: Pool, before: int, after: int, *, now: float) -> None:
        """The policy sampled *pool* (every 15 s): tell the controller of a shrink."""
        controller = self._controllers.get(pool)
        if controller is not None and after < before:
            controller.on_policy_shrink(now, before, after)

    def cap_policy_raise(self, pool: Pool, current: int, proposed: int) -> int:
        """What the policy's grow branch may raise *pool* to: past the controller's growth threshold, one record at a time."""
        controller = self._controllers.get(pool)
        if controller is None or self._fallen_back:
            return proposed
        return cap_growth(controller.growth_threshold, current, proposed)

    def applied(self, pool: Pool, value: int) -> None:
        """The limit really written for an owned pool (the controller undoes a raise the policy's memory target refused)."""
        self._controllers[pool].commit(value)

    # -- the tick -------------------------------------------------------------------------------------------------------
    def step(
        self, now: float, policy: PolicyRead, loads: Mapping[Pool, GateLoad], current: Mapping[Pool, int], *,
        memory_incident: bool,
    ) -> TickResult:
        """One tick over the index pools. *loads* has a reading for every pool that has a gate; a pool without one is not owned.

        All or nothing. Every input is read first, and each pool's signals are built, before anything changes; the controllers are
        then stepped, and if any step fails they are put back as they were. What the tick keeps of its own (baselines, credits, the
        reasons, the pools it owns) is changed only after every step has succeeded, so a failure anywhere leaves this object and its
        controllers exactly as they were, and the tick can be run again."""
        previous = self._previous
        period = None if previous.at is None else max(1e-6, now - previous.at)
        # -- 1. read: nothing here changes the tick ---------------------------------------------------------------------
        keys = self._sources.keys.snapshot()
        lead = self._sources.lead.snapshot()
        writes = self._sources.writes.snapshot()
        feedback = self._sources.feedback.snapshot()
        lease_wait = max((r.wait_s for r in (s.snapshot() for s in self._leases) if r is not None), default=0.0)
        admissions_after = dict(previous.admissions)
        key_signals = self._key_signals(keys, previous, admissions_after)
        new_leads = lead.recent[max(0, len(lead.recent) - max(0, lead.total - previous.lead_total)):] if previous.at is not None else ()
        write_errors = max(0, writes.errors_total - previous.writes_errors) if previous.at is not None else 0
        throttles_now = {pool: self._pool_throttles(feedback, pool) for pool in RECORD_POOLS}
        graph, graph_after = self._graph_wait(feedback, previous)
        answered_after: dict[Pool, int] = {}
        owed_after: dict[Pool, int] = dict(previous.owed)
        loads_after = dict(previous.loads)
        unlanded_by_pool = {
            pool: admitted_since_last(loads[pool].in_use, previous.loads[pool].in_use, loads[pool].completions - previous.loads[pool].completions)
            for pool in RECORD_POOLS
            if pool in loads and pool in previous.loads
        }
        if period is not None:
            # Each memory read reserves every index pool, so both pools' admissions this tick are owed before the first pool is sized.
            # The memory sample only changes with the policy's, so the records admitted since it stay charged on every tick until then.
            for pool, unlanded in unlanded_by_pool.items():
                owed_after[pool] = owed_after.get(pool, 0) + unlanded
        plan: list[tuple[Pool, PoolSignals, GateLoad]] = []
        figures: dict[Pool, MemoryFigures] = {}
        for pool in RECORD_POOLS:
            load, before = loads.get(pool), previous.loads.get(pool)
            if load is None or before is None or period is None:
                if load is not None:
                    loads_after[pool] = load
                continue  # the first reading of a pool: nothing to difference yet
            state = policy.state.get(pool)
            unlanded = unlanded_by_pool[pool]
            memory = self._memory.read(pool, owed_after)  # None: no figure, so the controller defers the pool
            if memory is not None:
                figures[pool] = memory
            limit_now = max(1, current[pool])
            signals = PoolSignals(
                now=now, in_use=load.in_use, keys=key_signals, mem_raw=policy.snapshot.mem_pressure_raw,
                memory_incident=memory_incident, write_ratio=writes.ratio, write_errors=write_errors, graph_wait_over=graph,
                throttles=self._new_throttles(previous, pool, throttles_now[pool], answered_after),
                room=None if memory is None else memory.room, blocked_acquires=load.blocked_acquires - before.blocked_acquires + before.waiting,  # started this period, or still queued from the last
                utilisation=(load.permit_seconds - before.permit_seconds) / (limit_now * period),
                lease_wait=lease_wait, cooling=now < state.cooldown_until, grow_hold=growth_hold(state.rule),
                new_leads=tuple(new_leads), dynamic_headroom=None if memory is None else memory.dynamic_headroom_gb,
                declared_per_record=None if memory is None else memory.declared_gb, k_hat=None if memory is None else memory.k_hat,
                k_obs=PRIOR_RATIO if memory is None else memory.k_obs, unlanded=unlanded, outstanding_gb=self._committed.outstanding_bytes(now, ratio=None if memory is None else max(memory.k_hat, memory.k_obs)) / _GIB, warm_unlanded=load.warm_unlanded, registry_limit=current[pool],
            )
            plan.append((pool, signals, load))
        # -- 2. step the controllers; a failure puts every one back ----------------------------------------------------
        saved = {pool: controller.snapshot() for pool, controller in self._controllers.items()}
        decisions: dict[Pool, Decision] = {}
        try:
            for pool, signals, _load in plan:
                decisions[pool] = self._controllers[pool].step(signals)
        except BaseException:
            for pool, state in saved.items():
                self._controllers[pool].restore(state)
            raise
        # -- 3. keep: assignments only, nothing here can fail -----------------------------------------------------------
        limits: dict[Pool, int] = {}
        reasons: dict[Pool, str] = {}
        owned: set[Pool] = set()
        deferred: set[Pool] = set()
        for pool, _signals, load in plan:
            decision = decisions[pool]
            self._reasons[pool] = decision.reason
            loads_after[pool] = load
            if decision.defer:
                deferred.add(pool)
                if decision.limit < current[pool]:  # a cut is not a raise: it is the controller's to make
                    limits[pool] = decision.limit
                    reasons[pool] = decision.reason
                continue
            owned.add(pool)
            limits[pool] = min(decision.limit, policy.memory_targets[pool])
            reasons[pool] = decision.reason
        # A pool with no throttle baseline yet takes it now: the policy's earlier answers are in it, so their credits are spent.
        for pool in RECORD_POOLS:
            if pool not in previous.throttles:
                answered_after[pool] = 0
        previous.answered.update(answered_after)
        previous.owed = owed_after
        previous.admissions = admissions_after
        previous.graph = graph_after
        previous.loads = loads_after
        self._lead_seconds = lead.seconds
        self._differenced |= {pool for pool, _s, _l in plan}
        previous.at = now
        previous.throttles = throttles_now
        previous.writes_errors = writes.errors_total
        previous.lead_total = lead.total
        self._owned = frozenset(owned)
        return TickResult(limits, reasons, frozenset(deferred), figures)

    # -- readings -------------------------------------------------------------------------------------------------------
    def _key_signals(self, keys: KeysReading, previous: _Previous, admissions_after: dict[str, tuple[int, int]]) -> tuple[KeySignals, ...]:
        """The key signals; each key's new admissions baseline is put in *admissions_after*, for the caller to keep once the tick is done."""
        out: list[KeySignals] = []
        for k in keys.keys:
            adm, zero = previous.admissions.get(k.key, (k.headroom.admissions, k.headroom.zero_wait_admissions))
            admissions_after[k.key] = (k.headroom.admissions, k.headroom.zero_wait_admissions)
            if k.records == 0 and k.headroom.admissions == adm and k.headroom.waiting_batches == 0:
                continue  # a key this process used before and nothing now embeds against: it has no say in how the pools grow
            out.append(KeySignals(
                limited=k.limited, weight=float(max(1, k.records)), share=k.headroom.share,
                admissions=k.headroom.admissions - adm, zero_wait_admissions=k.headroom.zero_wait_admissions - zero,
                waiting_batches=k.headroom.waiting_batches, capped=k.headroom.capped,
            ))
        return tuple(out)

    @staticmethod
    def _graph_wait(feedback: FeedbackSnapshot, previous: _Previous) -> tuple[bool | None, tuple[int, float] | None]:
        """Whether graph calls waited for a pooled connection, on average, over the period (``None`` when the graph store reports nothing),
        and the baseline for the next period, which the caller keeps once the tick is done."""
        wait = feedback.pool_waits.get("neo4j")
        if wait is None:
            return None, previous.graph
        before = previous.graph
        after = (wait.count, wait.seconds)
        if before is None or wait.count <= before[0]:
            return False, after
        return (wait.seconds - before[1]) / (wait.count - before[0]) > GRAPH_POOL_WAIT_OVER_S, after

    @staticmethod
    def _new_throttles(previous: _Previous, pool: Pool, total: int, answered_after: dict[Pool, int]) -> int:
        """The throttles since the last step, less those the policy already answered (which are used up as they show).

        The credits left are put in *answered_after*, for the caller to keep once the whole tick has been stepped."""
        seen = max(0, total - previous.throttles.get(pool, total))
        answered = previous.answered.get(pool, 0)
        used = min(seen, answered)
        if answered:
            answered_after[pool] = answered - used
        return seen - used

    @staticmethod
    def _pool_throttles(feedback: FeedbackSnapshot, pool: Pool) -> int:
        """Provider throttles since the start that this pool's records can cause (a service only the other index pool calls does not count)."""
        other = {name for name, owner in SERVICE_POOL.items() if owner is not pool}
        return sum(n for name, n in feedback.totals.throttles.items() if name not in other)
