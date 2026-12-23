"""ResourceGovernor: owns the probe, registry, gates and the sample loop that
ties them together (plan section 3). This is the class other services
construct at process startup and share across their consumers/routes.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import TYPE_CHECKING, Any, TypeVar

from app.core.org_context import spawn_detached
from app.services.resource_governor import shape_scan
from app.services.resource_governor.committed_memory import (
    CommittedMemory,
    ReservationLedger,
    committed_declared_gb,
)
from app.services.resource_governor.container_link import auto_inputs as _auto_inputs
from app.services.resource_governor.download_ahead import (
    HEAVY_DOWNLOAD_AHEAD,
    DownloadAhead,
)
from app.services.resource_governor.explain import (
    PRESSURE_REASONS,
    BrakeReason,
    brake_reason,
)
from app.services.resource_governor.feedback import (
    DownstreamFeedback,
    FeedbackWindow,
    get_default_downstream_feedback,
)
from app.services.resource_governor.gate import AdmissionGate, StartRateLimiter
from app.services.resource_governor.lanes import (
    POOL_WORKERS_ENV,
    LaneBudget,
    explicit_setting,
    lanes_health,
    open_lane_budget,
    parse_lanes_mode,
    plan_for_governor,
)
from app.services.resource_governor.memory_budget import MemoryBudget
from app.services.resource_governor.models import (
    Ceilings,
    ControllerState,
    LimitRule,
    Limits,
    Pool,
    PoolDemand,
    ResourceSnapshot,
    merge_cooldown_causes,
)
from app.services.resource_governor.pod_memory import ProbeMemoryView
from app.services.resource_governor.policy import (
    CPU_BRAKE_PRESSURE_AVG10,
    CPU_BRAKE_THROTTLED_RATIO,
    CPU_BRAKE_UTILISATION,
    EMBEDDING_CPU_RESERVATION,
    EMBEDDING_CPU_RESERVATION_MAX_FRACTION,
    HEAVY_PARSE_SLOTS_PER_CPU,
    HEAVY_PARSE_WORKING_SET_GB,
    INCIDENT_COOLDOWN_SECONDS,
    INDEX_HEADROOM,
    INDEX_HEAVY_WORKING_SET_GB,
    INDEX_LIGHT_WORKING_SET_GB,
    INDEX_SLOTS_PER_CPU,
    INDEX_TOTAL_MAX,
    LIGHT_PARSE_SLOTS_PER_CPU,
    MEM_HARD,
    MEM_SOFT,
    SAMPLE_INTERVAL_SECONDS,
    SAMPLE_JITTER_SECONDS,
    YIELD_GROW_CONFIRM_SAMPLES,
    YIELD_POOLS,
    HeavyWorkingSet,
    ceiling_cpus,
    ceiling_for,
    cgroup_heavy_parse_limit,
    floor_for,
    free_memory_share_bytes,
    memory_target,
    next_limits,
    pressure_floor,
    resolve_ceilings,
    resolve_heavy_working_set,
    split_ceilings,
    start_limits,
    start_rate_limiter_params,
    start_state,
    startup_brake,
    warm_start_limits,
)
from app.services.resource_governor.probe import (
    ResourceProbe,
    build_probe,
    effective_cpu_count,
    memory_domain_id,
)
from app.services.resource_governor.record_concurrency import PoolConfig
from app.services.resource_governor.record_memory import MemoryReader, MemorySample
from app.services.resource_governor.record_wiring import (
    RECORD_POOLS,
    TICK_JITTER_SECONDS,
    TICK_SECONDS,
    PolicyRead,
    RecordSources,
    RecordTick,
)
from app.services.resource_governor.registry import LimitRegistry
from app.services.resource_governor.shared_slots import (
    SharedSlots,
    SlotHold,
    open_shared_slots,
)
from app.services.resource_governor.yield_signal import YieldState

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable, Iterator, Mapping
    from collections.abc import Set as AbstractSet
    from pathlib import Path

    from app.services.resource_governor.signals import LeaseWaitReading, SignalSource
    from app.services.resource_governor.yield_signal import YieldSignal


_T = TypeVar("_T")

# /health reads its statistics in threads of its own. The default executor also
# runs parse work (Docling conversions, asyncio.to_thread offloads), and a
# liveness probe must not queue behind it. Threads start on first use.
_HEALTH_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="health-stats")


#: Memory-only looks taken before the first full sample, at 1/3 and 2/3 of its delay.
STARTUP_BRAKE_STEPS = 2


async def run_for_health(fn: Callable[..., _T], *args: object) -> _T:
    """Run a blocking statistics call for ``/health`` off the event loop and off the parse executor."""
    return await asyncio.get_running_loop().run_in_executor(_HEALTH_EXECUTOR, functools.partial(fn, *args))


def _fmt_bytes(value: int | None) -> str:
    if value is None:
        return "unknown"
    return f"{value / (1024 ** 3):.2f}GiB"


def _fmt_ratio(value: float | None) -> str:
    return "unknown" if value is None else f"{value:.0%}"


class ResourceGovernor:
    """Resource-adaptive admission control shared by parsing, indexing and
    Docling processes."""

    def __init__(
        self,
        *,
        logger: logging.Logger,
        env_parse: int | None = None,
        env_index: int | None = None,
        worker_count: int = 1,
        heavy_parse_slots_dir: Path | None = None,
        reserve_embedding_cpus: bool = False,
        probe: ResourceProbe | None = None,
        feedback: DownstreamFeedback | None = None,
        sample_interval: float = SAMPLE_INTERVAL_SECONDS,
        jitter: float = SAMPLE_JITTER_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
        heavy_working_set_gb: float | None = None,
        yield_signal: YieldSignal | None = None,
        remote_parse_slots: int | None = None,
        record_sources: RecordSources | None = None,
        record_memory: MemoryReader | None = None,
    ) -> None:
        self._logger = logger
        # Code sandbox runs waiting for memory this container shares ask
        # indexing to slow down through it; only the indexing governor reads it.
        self._yield = yield_signal
        self._yield_state = YieldState()
        self._yield_read_failed = False
        # The Docling service's own working set; the other services leave it unset.
        self._docling_working_set_gb = heavy_working_set_gb
        self._heavy_ws = resolve_heavy_working_set()
        self._probe = probe or build_probe()
        self._feedback = feedback or get_default_downstream_feedback()
        self._sample_interval = sample_interval
        self._jitter = jitter
        self._clock = clock
        self._sleep = sleep
        self._rng = rng
        self._worker_count = max(1, worker_count)

        initial_snapshot = self._probe.snapshot()
        if initial_snapshot.source == "error":
            # A transient failure on the very first read (e.g. cgroup files
            # not yet mounted during container startup) would otherwise lock
            # in the fallback cpu_quota=1.0 for the ceilings' entire process
            # lifetime, since they're resolved once here and never redone.
            # One immediate retry is enough to ride out a startup race.
            self._logger.warning(
                "ResourceGovernor: initial probe snapshot failed; retrying once before resolving ceilings"
            )
            initial_snapshot = self._probe.snapshot()
        # ``PIPESHUB_CAPACITY_PROFILE=auto`` only: sizes from the capacity plan and joins the container
        # controller. Without it the calls below are exactly what they have always been.
        auto = _auto_inputs(self._worker_count, sample_interval)
        self._fleet_ceilings: Ceilings = resolve_ceilings(
            initial_snapshot,
            env_parse,
            env_index,
            reserve_embedding_cpus=reserve_embedding_cpus,
            **(auto.resolve_kwargs if auto is not None else {}),
        )
        if remote_parse_slots:
            from app.services.parsing.remote_concurrency import lift_ceilings
            # Parsing runs in another pod: the ceilings hold that many parses, not this CPU's share.
            self._fleet_ceilings = lift_ceilings(self._fleet_ceilings, remote_parse_slots, env_index)
        container_fleet = self._fleet_ceilings  # the whole container's: what the shared ramp is sized against
        if auto is not None and not remote_parse_slots:
            # A service that parses elsewhere holds no local parse share of the member budget (and does not join the
            # container's shared ramp below): its heavy ceiling is the remote pool's width, not this CPU's.
            self._fleet_ceilings = auto.partition(self._fleet_ceilings)
        self._ceilings: Ceilings = split_ceilings(self._fleet_ceilings, self._worker_count)
        # Only shared when there are workers to share with: one process's
        # heavy gate already holds it to free memory.
        self._heavy_parse_slots: SharedSlots | None = (
            open_shared_slots(heavy_parse_slots_dir, self._fleet_ceilings.heavy)
            if heavy_parse_slots_dir is not None and self._worker_count > 1
            else None
        )
        # Without the slots nothing holds N workers' heavy parses to free
        # memory, so the cluster lease falls back to one worker's share, as
        # it was sized before the leases covered every worker.
        self._heavy_parse_lease_limit = (
            self._ceilings.heavy
            if self._worker_count > 1 and self._heavy_parse_slots is None
            else self._fleet_ceilings.heavy
        )
        if self._ceilings.index_light == 0:
            # Only reachable when an explicit MAX_CONCURRENT_INDEXING is too
            # small to split (a total of 1 cannot be two tiers each floored at
            # 1), so resolve_ceilings collapses light away and every record
            # routes to heavy. Worth saying out loud: on this node light
            # records queue behind heavy ones, which the tier split otherwise
            # prevents.
            self._logger.warning(
                "MAX_CONCURRENT_INDEXING=%s leaves no room to split the "
                "in-flight budget by tier; all records share one pool of %d. "
                "Light records will queue behind heavy ones. Raise it to at "
                "least 2 to restore the split.",
                env_index,
                self._ceilings.index,
            )

        self._state_lock = threading.Lock()
        # The limits a pool had before a start-up look lowered it; the first full sample decides from these (under _state_lock), except a
        # heavy-parse pool a memory incident was reported for: that saved limit is discarded (newer evidence wins).
        self._before_looks: dict[Pool, int] = {}
        # Where the pools begin: the warm start, or narrower when this process starts already at the soft memory line.
        self._start_limits = start_limits(initial_snapshot, self._ceilings, self._worker_count, self._policy_working_set())
        if self._start_limits != warm_start_limits(self._ceilings):
            self._logger.warning(
                "ResourceGovernor: starting at mem_pressure=%s (soft line %.0f%%); pools begin at %s instead of the warm start, and widen only as pressure stays under the soft line",
                _fmt_ratio(initial_snapshot.mem_pressure_raw), MEM_SOFT * 100,
                ", ".join(f"{pool.value}={self._start_limits.get(pool)}" for pool in Pool),
            )
        self._registry = LimitRegistry(self._start_limits)
        self._state = start_state(self._start_limits, warm_start_limits(self._ceilings))
        self._container = (
            auto.link(container_fleet, self._ceilings, self._logger, initial_snapshot, self._policy_working_set(), self._resident_lane_workers) if auto is not None and not remote_parse_slots else None
        )

        # Adaptive record concurrency (``None`` sources: static limits, exactly what the policy alone sets). The tick raises the index
        # pools it has signals for; the policy keeps every shrink and raises the rest.
        self._record: RecordTick | None = None
        self._shared_bound: dict[Pool, int] = {}  # per index pool: the limit the shared ramp last gave this process (auto profile only)
        self._policy_read: PolicyRead | None = None
        self._incident_pending = False
        # What admitted records are still to add to the reading: every gate reserves into it, the record tick reads it.
        self._committed: CommittedMemory = ReservationLedger(committed_declared_gb(), worker_count=self._worker_count)
        self._committed.observe(initial_snapshot, self._clock())  # what the cgroup holds before any record of this process, and the room admission starts from
        if record_sources is not None:
            warm = self._start_limits
            self._record = RecordTick(record_sources, memory=record_memory, committed=self._committed, configs={
                pool: PoolConfig(
                    initial=warm.get(pool),
                    floor=pressure_floor(pool, ceiling_for(pool, self._ceilings), self._worker_count),
                    ceiling=ceiling_for(pool, self._ceilings),
                )
                for pool in RECORD_POOLS
            })

        if self._record is not None:
            # The one ordering point for the idle reading: what the process uses before any gate exists, so before a consumer can admit.
            self._record.observe_policy_sample(MemorySample(initial_snapshot, {}, self._worker_count))

        self._gates_lock = threading.Lock()
        self._gates: dict[Pool, AdmissionGate] = {}
        # HEAVY_PARSE's admission rate scales with the heavy-parse ceiling.
        heavy_rate_interval, heavy_rate_capacity = start_rate_limiter_params(self._ceilings.heavy)
        self._rate_limiters: dict[Pool, StartRateLimiter] = {
            Pool.HEAVY_PARSE: StartRateLimiter(
                heavy_rate_interval, heavy_rate_capacity, clock=clock,
            ),
        }

        self._stats_lock = threading.Lock()
        self._last_snapshot: ResourceSnapshot = initial_snapshot
        self._last_demand: dict[Pool, PoolDemand] = {pool: PoolDemand.empty() for pool in Pool}
        self._last_feedback: FeedbackWindow = FeedbackWindow.empty()
        # Read-only observability, folded under _stats_lock with the fields above: how many
        # samples have been taken, when the last one finished, and what the feedback windows
        # have summed to.
        self._sample_seq = 0
        self._last_sample_at: float | None = None
        self._feedback_totals: dict[str, dict[str, int]] = {
            "throttles": {}, "timeouts": {}, "exhaustions": {}, "unavailable": {},
        }
        # Monotonic count of brake entries per pool and pressure reason, counted at the decision that
        # enters the brake (under _state_lock), read with the rest of the admission block.
        self._brake_entries: dict[str, dict[str, int]] = {}
        self._brake_reasons: dict[str, str] = {}  # the reason each pool is held for as of the last decision
        self._memory_reasons: dict[str, BrakeReason] = {}  # the kind of memory brake a pool was last in
        # Threads waiting on the shared heavy-parse slots (slot_wait()).
        self._slot_waiting = 0
        self._slot_wait_lock = threading.Lock()
        # Readers of how long the oldest queued event has waited (see ``add_waiting_source``).
        self._waiting_sources: list[Callable[[], Mapping[str, Any]]] = []

        # Records too big for the count limits reserve their memory here.
        self.memory_budget = MemoryBudget()
        self.memory_budget.limit = free_memory_share_bytes(initial_snapshot, self._worker_count)
        # The lowest working set of the cgroup any sample has read: the idle baseline a record's estimate sits on.
        self._idle_bytes: int | None = None
        self._note_idle(initial_snapshot)
        # Heavy records downloaded but not yet holding a parse permit.
        self.download_ahead = DownloadAhead(HEAVY_DOWNLOAD_AHEAD)

        self._running = False
        self._lanes_lock = threading.Lock()
        self._lanes: LaneBudget | None = None
        self._lanes_built = False

        self._logger.info(
            "ResourceGovernor initialised: probe_source=%s cpu_quota=%.2f mem_limit=%s "
            "ceilings(heavy_parse=%d light_parse=%d index_heavy=%d index_light=%d) "
            "worker_count=%d start_limits(heavy_parse=%d light_parse=%d "
            "index_heavy=%d index_light=%d) "
            "— parse ceilings are %.2f (heavy) / %.2f (light) slots per CPU capped by "
            "MAX_CONCURRENT_PARSING; each index ceiling is %.2fx its own parse tier, "
            "with the two together capped by MAX_CONCURRENT_INDEXING or, when unset, "
            "by %.1f slots per CPU (at most %d) so in-flight fan-out stays within what "
            "the downstream pools can take; heavy is sized first and light keeps a "
            "reserve, so a queue of heavy records can never consume the budget light "
            "records need; every "
            "pool ramps from its floor toward its ceiling, and heavy_parse "
            "(~%.2fGiB/slot), index_heavy (~%.2fGiB/slot) and index_light "
            "(~%.2fGiB/slot) are additionally held to what free memory can hold",
            initial_snapshot.source,
            initial_snapshot.cpu_quota,
            _fmt_bytes(initial_snapshot.mem_limit_bytes),
            self._ceilings.heavy,
            self._ceilings.light,
            self._ceilings.index_heavy,
            self._ceilings.index_light,
            self._worker_count,
            self._registry.get(Pool.HEAVY_PARSE),
            self._registry.get(Pool.LIGHT_PARSE),
            self._registry.get(Pool.INDEX_HEAVY),
            self._registry.get(Pool.INDEX_LIGHT),
            HEAVY_PARSE_SLOTS_PER_CPU,
            LIGHT_PARSE_SLOTS_PER_CPU,
            INDEX_HEADROOM,
            INDEX_SLOTS_PER_CPU,
            INDEX_TOTAL_MAX,
            HEAVY_PARSE_WORKING_SET_GB,
            INDEX_HEAVY_WORKING_SET_GB,
            INDEX_LIGHT_WORKING_SET_GB,
        )
        if reserve_embedding_cpus:
            # Mirrors resolve_ceilings: the reservation is capped at a share of
            # the quota so it cannot flatten heavy on a small host.
            ceiling_quota = ceiling_cpus(initial_snapshot.cpu_quota)
            reservation = min(
                EMBEDDING_CPU_RESERVATION,
                ceiling_quota * EMBEDDING_CPU_RESERVATION_MAX_FRACTION,
            )
            self._logger.info(
                "ResourceGovernor: local CPU embedding model configured — %.2f of "
                "%.2f CPU held back from the heavy-parse ceiling (derived from the "
                "remaining %.2f) so the co-located embedding server keeps cores to "
                "embed with while Docling is converting; set "
                "GOVERNOR_EMBEDDING_CPU_RESERVATION=0 to size heavy off the full "
                "quota, or raise it if embedding is still starved",
                reservation,
                ceiling_quota,
                max(0.0, ceiling_quota - reservation),
            )
        self._logger.info(
            "ResourceGovernor start-rate limiters: heavy_parse=%.1f/s (burst %d) "
            "— sustained admission rate for this pool is capped independently "
            "of its concurrency limit; raise MAX_CONCURRENT_PARSING if this "
            "rate looks like the real bottleneck",
            1.0 / heavy_rate_interval, heavy_rate_capacity,
        )
        if initial_snapshot.mem_baseline_bytes is not None:
            self._logger.info(
                "ResourceGovernor memory baseline: %s subtracted from raw working "
                "set (raw=%s adjusted=%s) before computing mem_pressure — this is "
                "memory the probe attributes to co-located idle services (e.g. "
                "Docling's model weights) rather than this pool's own workload; "
                "override with GOVERNOR_BASELINE_MEMORY_MB if this looks wrong",
                _fmt_bytes(initial_snapshot.mem_baseline_bytes),
                _fmt_bytes(initial_snapshot.mem_working_set_raw_bytes),
                _fmt_bytes(initial_snapshot.mem_working_set_bytes),
            )
        else:
            self._logger.info(
                "ResourceGovernor memory baseline: still calibrating (first few "
                "samples use raw mem_pressure unadjusted); set "
                "GOVERNOR_BASELINE_MEMORY_MB to skip auto-calibration"
            )

    # -- gates ------------------------------------------------------------

    def gate(self, pool: Pool) -> AdmissionGate:
        """Return the (memoised) ``AdmissionGate`` for *pool*.

        Intended to be called once per pool from the single event loop that
        will actually use it (the consumer's worker loop or the service's
        uvicorn loop). A second, different loop calling this for the same
        pool receives the same gate object and will hit the ``RuntimeError``
        documented on ``AdmissionGate`` — the intended safety net, since
        this process only ever runs one active consumer/route loop per pool.
        """
        with self._gates_lock:
            existing = self._gates.get(pool)
            if existing is not None:
                return existing
            created = AdmissionGate(
                pool,
                self._registry,
                rate_limiter=self._rate_limiters.get(pool),
                clock=self._clock,
                warm_start=self._warm_start(pool),
                committed=self._committed,
                floor=pressure_floor(pool, ceiling_for(pool, self._ceilings), self._worker_count) if pool in RECORD_POOLS else 0,
            )
            self._gates[pool] = created
            return created

    def _warm_start(self, pool: Pool) -> int:
        """How many of an index pool's first permits are warm-start permits (the record controller waits for them to land); none for any other pool or without record control."""
        if self._record is None or pool not in RECORD_POOLS:
            return 0
        return self._start_limits.get(pool)

    @property
    def ceilings(self) -> Ceilings:
        """This process's share: what its own gates are clamped to."""
        return self._ceilings

    @property
    def lanes(self) -> LaneBudget | None:
        """The CPU lane budget of this memory domain; ``None`` unless ``PARSE_LANES=on``.

        Built on first use, never in ``off``, and closed with the governor.
        """
        with self._lanes_lock:
            if not self._lanes_built:
                self._lanes_built = True
                if parse_lanes_mode() == "on":
                    plan = plan_for_governor(self, effective_cpu_count())
                    self._lanes = open_lane_budget(
                        plan,
                        local_share=max(1, self._ceilings.heavy // 2),
                        plan_refresh=lambda: plan_for_governor(self, effective_cpu_count()),
                    )
            return self._lanes

    def _resident_lane_workers(self) -> int:
        """The parse workers resident in this memory domain (running or warm), for the memory baseline. Zero without lanes.

        One try at each lane mutex: ``TimeoutError`` when another process holds one (the caller treats that as not known)."""
        if parse_lanes_mode() != "on":
            return 0
        lanes = self.lanes
        return 0 if lanes is None else lanes.held_count(0.0)[1]

    @property
    def fleet_ceilings(self) -> Ceilings:
        """The ceilings for every worker process of this service together,
        before ``ceilings`` split them. The cluster-wide leases are sized
        from these, since every worker takes the same ones."""
        return self._fleet_ceilings

    @property
    def heavy_parse_lease_limit(self) -> int:
        """The cluster-wide heavy ``parsing`` lease limit: the heavy budget
        for every worker, or, with several workers and no shared slots to
        hold them to free memory, one worker's share."""
        return self._heavy_parse_lease_limit

    def try_acquire_heavy_parse_slots(self, count: int = 1) -> SlotHold | None:
        """Take *count* of the heavy-parse slots every worker process of this
        container shares, held to ``cgroup_heavy_parse_limit`` for the last
        sample. ``None`` means no room yet. Without shared slots (one worker,
        or none configured) this always succeeds with an empty hold.
        """
        if self._heavy_parse_slots is None:
            return SlotHold()
        with self._stats_lock:
            snapshot = self._last_snapshot
        limit = cgroup_heavy_parse_limit(snapshot, self._fleet_ceilings, self._policy_working_set())
        if self._yield is not None:
            with self._state_lock:
                holdoff = self._state.get(Pool.HEAVY_PARSE).yield_holdoff
            if self._yield_state.active or holdoff > 0:
                # Each worker's own heavy limit stops at its floor, so N workers
                # would keep N floors running while code sandbox runs wait for
                # memory. Until this worker's holdoff runs out, the workers
                # together hold to the floor one worker alone would have.
                limit = min(limit, floor_for(Pool.HEAVY_PARSE, self._fleet_ceilings.heavy))
        return self._heavy_parse_slots.try_acquire(limit, count)

    @contextlib.contextmanager
    def slot_wait(self) -> Iterator[None]:
        """Count a caller polling for the shared heavy-parse slots (read by ``admission_explain``)."""
        with self._slot_wait_lock:
            self._slot_waiting += 1
        try:
            yield
        finally:
            with self._slot_wait_lock:
                self._slot_waiting -= 1

    def add_waiting_source(self, source: Callable[[], Mapping[str, Any]]) -> None:
        """Register a reader of how long the oldest event this process owes work on has waited.

        ``source`` returns ``{"oldest_not_started_s": seconds or None, ...}`` and must not block: it
        is called from ``stats()``, which the health endpoint and the load signal read. Read-only:
        nothing here changes a limit or an admission.
        """
        if source not in self._waiting_sources:
            self._waiting_sources.append(source)

    def _waiting_stats(self) -> dict[str, Any]:
        """The ``waiting`` block of ``stats()``: the oldest of every source's age. Empty with no source."""
        oldest: float | None = None
        for source in list(self._waiting_sources):
            try:
                age = source().get("oldest_not_started_s")
            except Exception:
                continue  # a reader that fails shows nothing; it cannot fail the health read
            if isinstance(age, (int, float)) and not isinstance(age, bool) and (oldest is None or age > oldest):
                oldest = float(age)
        return {"oldest_not_started_s": oldest}

    @property
    def heavy_working_set(self) -> HeavyWorkingSet:
        """The working set a heavy permit assumes as of the last sample, and where it came from."""
        return self._heavy_ws

    def _policy_working_set(self) -> float | None:
        """What to hand the policy: the resolved figure where it differs from the legacy rule, else
        ``None`` so the legacy rule itself decides (``off`` never passes a figure)."""
        ws = self._heavy_ws
        return ws.gb if ws.source in ("measured", "docling") else None

    def _measured_base_applies(self) -> bool:
        """Whether the PdfPlumber parent base may replace the old heavy working set.

        Only while a shared lane budget charges the worker's memory: the mode is on, the pool is
        sized by the plan (no explicit ``PARSE_POOL_WORKERS``, which is private or none), and the
        budget's slots and ledger are shared and healthy. A degraded or local budget protects this
        process alone, so the old margin returns at the next sample.
        """
        if parse_lanes_mode() != "on" or os.name != "posix":
            return False
        if explicit_setting(POOL_WORKERS_ENV) is not None:
            return False
        lanes = self._lanes
        return lanes is not None and lanes.shared()

    def _resolve_heavy_working_set(self) -> HeavyWorkingSet:
        on = parse_lanes_mode() == "on"
        return resolve_heavy_working_set(
            measured_base=self._docling_working_set_gb is None and self._measured_base_applies(),
            docling_gb=self._docling_working_set_gb if on else None,
        )

    def limit(self, pool: Pool) -> int:
        """Current adaptive limit for *pool*. Safe from any thread."""
        return self._registry.get(pool)

    def ceiling(self, pool: Pool) -> int:
        """*pool*'s fixed upper bound, resolved at startup; its adaptive limit never exceeds it."""
        return ceiling_for(pool, self._ceilings)

    # -- sampling loop -----------------------------------------------------

    async def run(self) -> None:
        """Sample resources and adjust limits until cancelled.

        Safe to run as a background task from a service's lifespan — a
        cancellation simply stops future sampling; already-issued limits
        are left as-is (never revoked, per plan principle 4).
        """
        self._running = True
        shape_scan.governor_started()
        ticks = spawn_detached(self._run_record_ticks(), name="record-ticks") if self._record is not None else None
        try:
            first = True
            while self._running:
                delay = self._sample_interval + self._rng() * self._jitter
                if first and self._container is None:
                    # Before the first full sample the limits are the start limits and nothing looks at memory for a
                    # whole interval. Look at one third and two thirds of it, memory rules only (``startup_brake``): the
                    # full sample then sees the interval's demand and state as it always did.
                    for _ in range(STARTUP_BRAKE_STEPS):
                        await self._sleep(delay / (STARTUP_BRAKE_STEPS + 1))
                        if not self._running:
                            break
                        try:
                            await self._startup_brake_once()
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            from app.utils.error_class import (
                                log_failure,  # imported here: the lane child processes import this module and must print nothing
                            )

                            log_failure(self._logger, "governor.startup_look", exc, include_error_text=False, note="keeping previous limits")
                    delay /= STARTUP_BRAKE_STEPS + 1
                first = False
                await self._sleep(delay)
                if not self._running:
                    break
                try:
                    await self._sample_once()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self._logger.exception("ResourceGovernor sample failed; keeping previous limits")
        finally:
            self._running = False
            if ticks is not None:
                ticks.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await ticks
            shape_scan.governor_stopped()

    async def _run_record_ticks(self) -> None:
        """Run ``record_tick`` every few seconds until cancelled; three failures in a row fall back to static limits for good."""
        tick = self._record
        assert tick is not None
        while self._running and tick.active:
            await self._sleep(TICK_SECONDS + self._rng() * TICK_JITTER_SECONDS)
            try:
                await self.record_tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                from app.utils.error_class import (
                    log_failure,  # imported here: the lane child processes import this module and must print nothing
                )

                log_failure(self._logger, "governor.record_tick_failed", exc, note="keeping previous limits")
                if tick.tick_failed():
                    self._logger.warning(
                        "ResourceGovernor: three record ticks failed in a row; record limits are static from here on"
                    )
            else:
                tick.tick_succeeded()

    def watch_lease_wait(self, source: SignalSource[LeaseWaitReading | None]) -> Callable[[], None]:
        """Let the record tick see how long a consumer's records wait for the cluster lease; the result stops that. No-op in static mode."""
        if self._record is None:
            return lambda: None
        return self._record.watch_lease_wait(source)

    @property
    def record_mode(self) -> str:
        """``adaptive`` while the tick raises the index pools it can; ``static`` otherwise (never enabled, or fell back)."""
        return "adaptive" if self._record is not None and self._record.active else "static"

    async def record_tick(self) -> None:
        """One record-concurrency tick: read the signals, and write the limits of the index pools the tick owns.

        The only writer that raises an index pool it owns: ``min(controller limit, the policy's memory target)``, never during a
        policy cooldown. It takes the same lock as ``_sample_once`` and ``report_memory_incident``, so the three never interleave.
        """
        tick = self._record
        if tick is None or not tick.active:
            return
        now = self._clock()
        with self._gates_lock:
            loads = {pool: gate.snapshot() for pool, gate in self._gates.items() if pool in RECORD_POOLS}
        with self._state_lock:
            policy = self._policy_read
            if policy is None or now - policy.at > self._sample_interval + self._jitter:
                tick.defer_all()  # no fresh policy reading: the policy alone raises the pools until there is one
                return
            current = {pool: self._registry.get(pool) for pool in RECORD_POOLS}
            incident = self._incident_pending
            result = tick.step(now, policy, loads, current, memory_incident=incident)
            if incident:
                self._incident_pending = False  # only once the tick has used it: a tick that fails keeps it for the retry
            changed: list[tuple[Pool, int, int]] = []
            for pool, wanted in result.limits.items():  # each is within the ceiling: min with the policy's memory target, or a cut
                value = wanted
                if self._container is not None and wanted > current[pool]:
                    # PIPESHUB_CAPACITY_PROFILE=auto: the registry's limit may not rise past what the shared ramp last allowed this process
                    # (the gate admits against the registry, not the shared ledger); a cut is never held back.
                    value = max(current[pool], min(wanted, self._shared_bound.get(pool, current[pool])))
                if self._registry.set(pool, value):
                    changed.append((pool, current[pool], value))
                tick.applied(pool, self._registry.get(pool))
        if changed:
            self._logger.info(
                "ResourceGovernor record limits changed: %s (%s)",
                ", ".join(f"{pool.value}:{old}->{new}" for pool, old, new in changed),
                ", ".join(
                    f"{pool.value}={result.reasons[pool]}"
                    + (f" in_use={loads[pool].in_use} {result.memory[pool].describe()}" if pool in result.memory else "")
                    for pool, _, _ in changed
                ),
            )

    def _apply_record_policy(
        self, current: Limits, proposed: Limits, feedback: FeedbackWindow, now: float, handled: AbstractSet[Pool],
    ) -> Limits:
        """Hand the policy's decision for the index pools to the record tick: cap a deferred pool's raise, and tell it of shrinks.

        Called under ``_state_lock``. A pool the tick owns was not raised by the policy (``record_controlled``), so only a shrink
        reaches the tick; a deferred pool's raise is the policy's own, one record at a time above a throttle threshold.
        """
        tick = self._record
        assert tick is not None
        values = dict(proposed.values)
        tick.note_policy_answered(feedback, {pool for pool in RECORD_POOLS if pool not in handled})
        for pool in RECORD_POOLS:
            before, after = current.get(pool), values[pool]
            if after > before:
                after = values[pool] = tick.cap_policy_raise(pool, before, after)
            tick.note_policy_sample(pool, before, after, now=now)
        return Limits(values=values)

    def _record_active(self) -> bool:
        """Whether the record tick answers this process's throttles (it does not once it has fallen back to static limits)."""
        return self._record is not None and self._record.active

    def stop(self) -> None:
        self._running = False

    def close(self) -> None:
        """Unsubscribe every gate created by this governor from the
        registry (see ``AdmissionGate.close``).

        Call once at shutdown, after ``stop()``/awaiting the sample task —
        a gate that outlives the event loop it was bound to would otherwise
        leak a registry callback that bounces onto a closed loop the next
        time a limit changes (harmless for a process that is exiting
        anyway, but avoided here since some lifespans re-run within the
        same process, e.g. under a test harness or a reload).
        """
        with self._gates_lock:
            gates = list(self._gates.values())
            self._gates.clear()
        for gate in gates:
            gate.close()
        slots, self._heavy_parse_slots = self._heavy_parse_slots, None
        if slots is not None:
            slots.close()
        with self._lanes_lock:
            lanes, self._lanes, self._lanes_built = self._lanes, None, True
        if lanes is not None:
            lanes.close()
        signal, self._yield = self._yield, None
        if signal is not None:
            signal.close()

    def _publish_policy(self, snapshot: ResourceSnapshot, state: ControllerState) -> None:
        """Keep what the policy just decided for the record tick, and show its memory reader the sample (under ``_state_lock``)."""
        if self._record is None:
            return
        with self._gates_lock:
            in_use = {pool: gate.in_use for pool, gate in self._gates.items()}
        self._record.observe_policy_sample(MemorySample(snapshot, in_use, self._worker_count))
        ws = self._policy_working_set()
        self._policy_read = PolicyRead(
            snapshot=snapshot, state=state, at=self._clock(),
            memory_targets={pool: memory_target(pool, snapshot, self._ceilings, self._worker_count, ws) for pool in RECORD_POOLS},
        )

    def _note_idle(self, snapshot: ResourceSnapshot) -> None:
        # Not the host's shortfall: a record refused against an idle figure that held it would be refused for good.
        used = snapshot.mem_own_bytes
        if used is not None and (self._idle_bytes is None or used < self._idle_bytes):
            self._idle_bytes = used

    def memory_view(self) -> ProbeMemoryView:
        """The probe this governor samples, as the pod memory guard's view of the cgroup."""
        return ProbeMemoryView(self._probe)

    def refusal_memory(self) -> tuple[int, int] | None:
        """``(limit, idle)`` in bytes for refusing a record no installation of this size can parse: the cgroup's
        memory limit (the host's total where there is none) and the lowest working set sampled so far. ``None``
        while either is unknown: nothing is refused on a guess."""
        with self._stats_lock:
            limit = self._last_snapshot.mem_limit_bytes
        if not limit or limit <= 0 or self._idle_bytes is None:
            return None
        return int(limit), int(self._idle_bytes)

    def _observe_committed(self, snapshot: ResourceSnapshot, now: float) -> None:
        """Hand the ledger a reading, and wake the gates: it may have opened room for a record the ledger refused."""
        self._committed.observe(snapshot, now)
        with self._gates_lock:
            gates = list(self._gates.values())
        for gate in gates:
            gate.wake()

    async def _startup_brake_once(self) -> None:
        """One look before the first full sample: shrink by the memory rules alone (``policy.startup_brake``).

        The look only lowers the registry. The limits the pools had before it are kept, and the first full sample decides
        from them as if no look had happened, so the looks hold new admissions down for a third of an interval or two and
        change what the policy decides afterwards in one case only: ``report_memory_incident`` for the heavy-parse pool
        discards that pool's saved limit (the incident is newer evidence than the limit it had before the looks), so the
        first full sample decides that pool from the registry's limit: the look's if it is lower, else the incident's.
        """
        now = self._clock()
        # A peek commits nothing (no CPU counter, no baseline calibration): the first full sample reads exactly what it would have without the looks.
        peek = getattr(self._probe, "peek", None) or self._probe.snapshot
        snapshot = await asyncio.to_thread(peek)
        self._observe_committed(snapshot, now)
        changed: list[tuple[Pool, int, int]] = []
        with self._state_lock:
            current = self._registry.snapshot()
            braked = startup_brake(
                current, snapshot, self._ceilings, now, self._sample_interval, self._worker_count, self._policy_working_set(),
            )
            for pool in Pool:
                if self._registry.set(pool, braked.get(pool)):
                    self._before_looks.setdefault(pool, current.get(pool))
                    changed.append((pool, current.get(pool), braked.get(pool)))
        if changed:
            self._logger.info(
                "ResourceGovernor limits changed: %s (mem_pressure=%s start-up look, source=%s)",
                ", ".join(f"{pool.value}:{old}->{new}" for pool, old, new in changed),
                _fmt_ratio(snapshot.mem_pressure_raw),
                snapshot.source,
            )

    async def _sample_once(self) -> None:
        now = self._clock()
        snapshot = await asyncio.to_thread(self._probe.snapshot)
        self.memory_budget.limit = free_memory_share_bytes(snapshot, self._worker_count)
        self._note_idle(snapshot)
        self._observe_committed(snapshot, now)
        lanes = self._lanes
        if lanes is not None:
            try:
                # File locks: off the event loop.
                await asyncio.to_thread(lanes.brake_step, snapshot.mem_pressure_raw)
            except Exception:
                self._logger.exception("ResourceGovernor: the lane brake step failed")
        self._heavy_ws = self._resolve_heavy_working_set()
        demand = self._drain_all_demand()
        feedback = self._feedback.drain()
        yield_state = await asyncio.to_thread(self._read_yield) if self._yield is not None else YieldState()

        # Held across the registry snapshot, the limit calculation, and the
        # resulting writes so report_memory_incident() (called from another
        # thread) can't have its emergency halving clobbered by a sample
        # that read the registry before the incident but writes after it.
        changed: list[tuple[Pool, int, int]] = []
        with self._state_lock:
            state_at_start = self._state
            current = self._registry.snapshot()
            if self._before_looks:
                current = Limits(values={p: self._before_looks.get(p, current.get(p)) for p in Pool})
                self._before_looks = {}
            handled = self._record.take_throttle_ownership() if self._record is not None else frozenset()
            new_limits, new_state = next_limits(
                current=current,
                snap=snapshot,
                ceilings=self._ceilings,
                state=self._state,
                demand=demand,
                now=now,
                interval=self._sample_interval,
                feedback=feedback,
                worker_count=self._worker_count,
                heavy_working_set_gb=self._policy_working_set(),
                host_yield=yield_state.active,
                record_controlled=self._record.owned if self._record is not None else frozenset(),
                throttles_handled=handled,
            )
            if self._record is not None:
                new_limits = self._apply_record_policy(current, new_limits, feedback, now, handled)
            if self._container is None:
                self._count_brake_entries(self._state, new_state, now)
                self._state = new_state
                self._publish_policy(snapshot, new_state)

                for pool in Pool:
                    new_value = new_limits.get(pool)
                    old_value = current.get(pool)
                    if self._registry.set(pool, new_value):
                        changed.append((pool, old_value, new_value))
            ws_gb = self._policy_working_set()
        if self._container is not None:
            # PIPESHUB_CAPACITY_PROFILE=auto only. The shared ledger is read and written under file locks: off the
            # event loop and outside the state lock, so a slow holder stalls neither the handlers nor an incident report.
            # The shared ramp runs in one elected process with that process's feedback, and every follower applies its result: with
            # record control on, throttles are answered per process (the tick, or this policy), never by the shared ramp.
            stepped = await asyncio.to_thread(
                self._container.step,
                own=(new_limits, new_state), snap=snapshot, ceilings=self._ceilings, demand=demand, now=now,
                interval=self._sample_interval, feedback=feedback if not self._record_active() else feedback.without_throttles(), heavy_working_set_gb=ws_gb,
            )
            with self._state_lock:
                new_limits, new_state = stepped
                raw = getattr(self._container, "shared_limits", None) or new_limits  # the shared ramp's own allowance, before this process holds a pool back
                self._shared_bound = {pool: raw.get(pool) for pool in RECORD_POOLS}  # the tick's raises stay within it
                current = self._registry.snapshot()
                if self._state is not state_at_start:
                    # report_memory_incident() ran meanwhile: its state and its halved heavy limit stand.
                    new_state = self._state
                    new_limits = Limits(values={
                        p: (min(new_limits.get(p), current.get(p)) if p is Pool.HEAVY_PARSE else new_limits.get(p))
                        for p in Pool
                    })
                if self._record is not None:
                    # The container's step may not raise a pool the record tick owns, and a pool the tick deferred recovers one record at a
                    # time past a throttle, as the policy's own raise does.
                    owned, tick = self._record.owned, self._record
                    new_limits = Limits(values={
                        p: (
                            min(new_limits.get(p), current.get(p)) if p in owned
                            else tick.cap_policy_raise(p, current.get(p), new_limits.get(p)) if p in RECORD_POOLS and new_limits.get(p) > current.get(p)
                            else new_limits.get(p)
                        ) for p in Pool
                    })
                self._count_brake_entries(self._state, new_state, now)
                self._state = new_state
                self._publish_policy(snapshot, new_state)
                for pool in Pool:
                    new_value = new_limits.get(pool)
                    old_value = current.get(pool)
                    if self._registry.set(pool, new_value):
                        changed.append((pool, old_value, new_value))

        with self._stats_lock:
            self._last_snapshot = snapshot
            self._last_demand = demand
            self._last_feedback = feedback
            self._sample_seq += 1
            self._last_sample_at = now
            for kind, counts in (
                ("throttles", feedback.throttles),
                ("timeouts", feedback.timeouts),
                ("exhaustions", feedback.pool_exhaustions),
                ("unavailable", feedback.unavailable),
            ):
                bucket = self._feedback_totals[kind]
                for service, count in counts.items():
                    bucket[service] = bucket.get(service, 0) + count

        if self._yield is not None:
            await self._after_yield_read(yield_state, new_limits)

        if not feedback.is_empty:
            self._logger.info(
                "ResourceGovernor downstream feedback this interval: %s", feedback.describe(),
            )
        if changed:
            self._logger.info(
                "ResourceGovernor limits changed: %s (mem_pressure=%s cpu_util=%s "
                "downstream=%s yield=%s source=%s)",
                ", ".join(f"{pool.value}:{old}->{new}" for pool, old, new in changed),
                _fmt_ratio(snapshot.mem_pressure),
                _fmt_ratio(snapshot.cpu_utilisation),
                feedback.describe(),
                "on" if yield_state.active else "off",
                snapshot.source,
            )
            shrank = any(new_value < old_value for _, old_value, new_value in changed)
            if shrank and snapshot.mem_baseline_bytes:
                # Surface raw and adjusted side by side so an operator can
                # see how much of the cgroup a co-located idle service is
                # holding, and judge whether the shrink reflects real
                # workload growth or a container that is simply too small
                # for its resident footprint.
                self._logger.info(
                    "ResourceGovernor shrink context: raw_mem_pressure=%s "
                    "(working_set=%s of %s) adjusted_mem_pressure=%s "
                    "(baseline=%s subtracted from both sides, usable=%s) — "
                    "raise GOVERNOR_MEM_SOFT if this deployment can safely "
                    "run closer to its cgroup limit",
                    _fmt_ratio(
                        snapshot.mem_working_set_raw_bytes / snapshot.mem_limit_bytes
                        if snapshot.mem_working_set_raw_bytes is not None and snapshot.mem_limit_bytes
                        else None
                    ),
                    _fmt_bytes(snapshot.mem_working_set_raw_bytes),
                    _fmt_bytes(snapshot.mem_limit_bytes),
                    _fmt_ratio(snapshot.mem_pressure),
                    _fmt_bytes(snapshot.mem_baseline_bytes),
                    _fmt_bytes(snapshot.mem_usable_bytes),
                )

        rate_limited = {
            pool: demand[pool].rate_limited_acquires
            for pool in Pool
            if demand[pool].rate_limited_acquires > 0
        }
        if rate_limited:
            with self._gates_lock:
                in_use_by_pool = {
                    pool: self._gates[pool].in_use for pool in rate_limited if pool in self._gates
                }
            self._logger.info(
                "ResourceGovernor start-rate limiter denied admission(s) this interval: %s "
                "(current in_use/limit: %s) — if in_use stays well below limit, throughput is "
                "capped by this burst smoother, not the concurrency limit",
                ", ".join(f"{pool.value}:{count}" for pool, count in rate_limited.items()),
                ", ".join(
                    f"{pool.value}={in_use_by_pool.get(pool, '?')}/{new_limits.get(pool)}"
                    for pool in rate_limited
                ),
            )

    def _read_yield(self) -> YieldState:
        """The code sandbox's yield signal; unreadable reads as off. Blocking."""
        assert self._yield is not None
        try:
            return self._yield.read_state()
        except Exception:
            if not self._yield_read_failed:
                self._yield_read_failed = True
                self._logger.warning(
                    "ResourceGovernor: the code sandbox yield signal cannot be read; ignoring it",
                    exc_info=True,
                )
            return YieldState()

    async def _after_yield_read(self, state: YieldState, limits: Limits) -> None:
        """Log a change of the signal and, while it is up, ack it with
        whether this worker's yielding pools are at their floor."""
        assert self._yield is not None
        was = self._yield_state.active
        self._yield_state = state
        if state.active and not was:
            self._logger.info(
                "ResourceGovernor: sandbox runs are waiting for memory; slowing indexing "
                "(index x0.75, heavy -1 per sample)",
            )
        elif was and not state.active:
            with self._state_lock:
                heavy = self._state.get(Pool.HEAVY_PARSE).yield_holdoff_set
            self._logger.info(
                "ResourceGovernor: sandbox yield released; growth resumes after %.0f s%s",
                YIELD_GROW_CONFIRM_SAMPLES * self._sample_interval,
                f", heavy parse after {heavy * self._sample_interval:.0f} s"
                if heavy > YIELD_GROW_CONFIRM_SAMPLES else "",
            )
        if not state.active:
            return
        at_floor = all(
            limits.get(pool) <= pressure_floor(pool, ceiling_for(pool, self._ceilings), self._worker_count)
            for pool in YIELD_POOLS
        )
        try:
            await asyncio.to_thread(self._yield.ack, os.getpid(), at_floor=at_floor)
        except Exception:
            self._logger.debug("ResourceGovernor: could not ack the sandbox yield signal", exc_info=True)

    def _count_brake_entries(self, old: ControllerState, new: ControllerState, now: float) -> None:
        """Count each pool that, by this decision, is braked for a pressure reason it was not braked for.

        Called under ``_state_lock``, so every decision is seen exactly once whatever the readers do.
        """
        entered: list[tuple[str, str]] = []
        reasons: dict[str, str] = {}
        memory_reasons = (BrakeReason.MEMORY_SOFT, BrakeReason.MEMORY_HARD, BrakeReason.MEMORY_TARGET)
        for pool in Pool:
            state = new.get(pool)
            last = BrakeReason(self._brake_reasons.get(pool.value, BrakeReason.NONE.value))
            cause = state.active_cooldown_cause(now)
            reason = brake_reason(state.rule.value, cause)
            holding = last not in (BrakeReason.NONE, BrakeReason.RAMPING, BrakeReason.FROZEN)
            if state.rule is LimitRule.COOLDOWN and cause == "memory":
                # The policy names one cause for every kind of memory pressure; the kind is the one this pool
                # was last braked for by a memory rule (soft when it never was).
                reason = self._memory_reasons.get(pool.value, BrakeReason.MEMORY_SOFT)
            elif state.rule is LimitRule.COOLDOWN and cause is None and holding:
                reason = last  # the window has run out but no decision has ended the cooldown yet
            elif state.rule is LimitRule.PRESSURE_UNKNOWN and state.cooldown_until > now and holding:
                reason = last  # a sample without a pressure reading does not end an open cooldown
            elif reason in memory_reasons:
                self._memory_reasons[pool.value] = reason
            reasons[pool.value] = reason.value
            if reason in PRESSURE_REASONS and reason != last:
                entered.append((pool.value, reason.value))
        with self._stats_lock:
            self._brake_reasons.update(reasons)
            for pool_name, reason_name in entered:
                row = self._brake_entries.setdefault(pool_name, {})
                row[reason_name] = row.get(reason_name, 0) + 1

    def _drain_all_demand(self) -> dict[Pool, PoolDemand]:
        with self._gates_lock:
            gates = dict(self._gates)
        return {
            pool: gates[pool].drain_demand() if pool in gates else PoolDemand.empty()
            for pool in Pool
        }

    def _yield_stats(self) -> dict[str, Any]:
        state = self._yield_state
        with self._state_lock:
            holdoff = max(self._state.get(pool).yield_holdoff for pool in YIELD_POOLS)
        return {
            "active": state.active,
            "since_s": None if state.since is None else round(max(0.0, self._clock() - state.since), 1),
            "ackers": state.ackers,
            "index_at_floor": state.index_at_floor,
            "holdoff_samples": holdoff,
        }

    # -- fast-reacting incident path ---------------------------------------

    def report_memory_incident(self, reason: str) -> None:
        """Immediately halve the heavy-parse pool and start an incident
        cooldown, without waiting for the next sample (plan section 4,
        "Memory incident feedback"). Safe to call from any thread — e.g. the
        PDF rasterizer's ``BrokenProcessPool`` handler or a ``MemoryError``
        catch, both of which react faster than the sample loop ever could.
        """
        now = self._clock()
        with self._state_lock:
            self._incident_pending = True  # the next record tick cuts the index pools it owns
            floor = floor_for(Pool.HEAVY_PARSE, self._ceilings.heavy)
            current = self._registry.get(Pool.HEAVY_PARSE)
            self._before_looks.pop(Pool.HEAVY_PARSE, None)  # newer evidence wins: what the pool had before the looks is older than this incident
            self._registry.set(Pool.HEAVY_PARSE, min(current, max(floor, current // 2)))  # an incident never raises a pool a hot start put below its floor
            before = self._state
            self._state = self._state.with_update(Pool.HEAVY_PARSE, replace(
                self._state.get(Pool.HEAVY_PARSE),
                healthy_streak=0,
                cooldown_until=now + INCIDENT_COOLDOWN_SECONDS,
                rule=LimitRule.MEM_INCIDENT,
                rule_since=now,
                cooldown_causes=merge_cooldown_causes(
                    self._state.get(Pool.HEAVY_PARSE).cooldown_causes,
                    (("memory", now + INCIDENT_COOLDOWN_SECONDS),),
                    now,
                ),
            ))
            self._count_brake_entries(before, self._state, now)
        self._logger.warning(
            "ResourceGovernor: memory incident reported (%s); heavy_parse halved", reason,
        )
        lanes = self._lanes
        if lanes is not None:
            try:
                lanes.report_incident()
            except Exception:
                self._logger.exception("ResourceGovernor: could not record the incident in the lane ledger")

    # -- observability ------------------------------------------------------

    def admission_explain(self) -> dict[str, Any]:
        """Why each pool admits what it admits, for health endpoints. Safe from any thread.

        Read-only: it never creates a gate, awaits, or touches a file or the network. Each read is
        a lock-guarded copy or a single attribute. CPU lanes are not included (reading them does
        file I/O); ``stats()["lanes"]`` carries them.
        """
        now = self._clock()
        # One decision at a time: the limits, the state and the brake reasons all come from the same one
        # (_state_lock, then _stats_lock, as everywhere else).
        with self._state_lock:
            limits = self._registry.snapshot()
            state = self._state
            with self._stats_lock:
                snapshot = self._last_snapshot
                demand = dict(self._last_demand)
                feedback = self._last_feedback
                seq = self._sample_seq
                sampled_at = self._last_sample_at
                totals = {kind: dict(counts) for kind, counts in self._feedback_totals.items()}
                brake_entries = {pool: dict(row) for pool, row in self._brake_entries.items()}
                brake_reasons = dict(self._brake_reasons)
        with self._gates_lock:
            gates = dict(self._gates)
        pools: dict[str, Any] = {}
        for pool in Pool:
            gate = gates.get(pool)
            pool_state = state.get(pool)
            window = demand.get(pool) or PoolDemand.empty()
            ceiling = ceiling_for(pool, self._ceilings)
            entry: dict[str, Any] = {
                "unit": "permits" if pool in (Pool.HEAVY_PARSE, Pool.LIGHT_PARSE) else "records",
                "inUse": gate.in_use if gate is not None else 0,
                "limit": limits.get(pool),
                "ceiling": ceiling,
                "floor": pressure_floor(pool, ceiling, self._worker_count),
                "waiting": gate.waiting if gate is not None else 0,
                "headBlock": gate.head_block if gate is not None else "none",
                "rule": pool_state.rule.value,
                "brakeReason": brake_reasons.get(pool.value),
                "ruleAgeSec": None if pool_state.rule_since is None else max(0.0, now - pool_state.rule_since),
                "cooldownRemainingSec": max(0.0, pool_state.cooldown_until - now),
                "window": {
                    "seq": seq,
                    "blocked": window.blocked_acquires,
                    "waitSec": window.total_wait_seconds,
                    "rateLimited": window.rate_limited_acquires,
                    "completions": window.completions,
                },
            }
            cause = pool_state.active_cooldown_cause(now)
            if cause is not None and pool_state.cooldown_until > now:
                entry["cooldownCause"] = cause
            if services := pool_state.active_services(now):
                entry["services"] = list(services)
            pools[pool.value] = entry
        slots = self._heavy_parse_slots
        shared: dict[str, int] | None = None
        if slots is not None:
            shared = {
                "capacity": slots.capacity,
                "limit": cgroup_heavy_parse_limit(snapshot, self._fleet_ceilings, self._policy_working_set()),
                "waiting": self._slot_waiting,
            }
        record_memory = self.memory_budget.stats()
        return {
            "v": 2,
            "sampleSeq": seq,
            "brakeEntries": brake_entries,
            "sampleAgeSec": None if sampled_at is None else max(0.0, now - sampled_at),
            "workerCount": self._worker_count,
            "memoryDomain": memory_domain_id(),
            "cpu": {
                "quota": snapshot.cpu_quota,
                "utilisation": snapshot.cpu_utilisation,
                "throttledRatio": snapshot.cpu_throttled_ratio,
                "psi": snapshot.cpu_pressure,
                "brakeAt": {
                    "util": CPU_BRAKE_UTILISATION,
                    "throttled": CPU_BRAKE_THROTTLED_RATIO,
                    "psi": CPU_BRAKE_PRESSURE_AVG10,
                },
            },
            "mem": {
                "pressureRaw": snapshot.mem_pressure_raw,
                "limitBytes": snapshot.mem_limit_bytes,
                "usableBytes": snapshot.mem_usable_bytes,
                "softAt": MEM_SOFT,
                "hardAt": MEM_HARD,
            },
            "pools": pools,
            "fleetCeilings": {
                "index_heavy": self._fleet_ceilings.index_heavy,
                "index_light": self._fleet_ceilings.index_light,
                "heavy_parse": self._fleet_ceilings.heavy,
                "light_parse": self._fleet_ceilings.light,
            },
            "downloadAhead": {
                "limit": self.download_ahead.limit,
                "inUse": self.download_ahead.stats()["in_use"],
                "waiting": self.download_ahead.waiting,
            },
            "recordMemory": {
                "limitBytes": record_memory["limit_bytes"],
                "reservedBytes": record_memory["reserved_bytes"],
                "waiting": record_memory["waiting"],
            },
            "sharedSlots": shared,
            "feedback": {
                "window": {"seq": seq, **feedback.as_dict()},
                "totals": totals,
            },
        }

    def stats(self) -> dict[str, Any]:
        """Snapshot for health endpoints / logs. Safe from any thread."""
        limits = self._registry.snapshot()
        with self._stats_lock:
            snapshot = self._last_snapshot
            demand = dict(self._last_demand)
            feedback = self._last_feedback
        with self._gates_lock:
            in_use = {pool.value: gate.in_use for pool, gate in self._gates.items()}
        return {
            "probe_source": snapshot.source,
            "cpu_quota": snapshot.cpu_quota,
            "cpu_utilisation": snapshot.cpu_utilisation,
            # Both can trip the CPU brake on their own, so a pool pinned at
            # its floor is unexplainable from cpu_utilisation alone.
            "cpu_pressure": snapshot.cpu_pressure,
            "cpu_throttled_ratio": snapshot.cpu_throttled_ratio,
            "mem_pressure": snapshot.mem_pressure,
            # The value every brake actually acts on. Without it a pool pinned
            # at its floor is unexplainable from the payload: mem_pressure is
            # baseline-credited and can read comfortably low while
            # mem_pressure_raw is over MEM_SOFT.
            "mem_pressure_raw": snapshot.mem_pressure_raw,
            "mem_limit_bytes": snapshot.mem_limit_bytes,
            "mem_usable_bytes": snapshot.mem_usable_bytes,
            "mem_working_set_raw_bytes": snapshot.mem_working_set_raw_bytes,
            "mem_baseline_bytes": snapshot.mem_baseline_bytes,
            "worker_count": self._worker_count,
            "fleet_ceilings": {
                "heavy_parse": self._fleet_ceilings.heavy,
                "light_parse": self._fleet_ceilings.light,
                "index": self._fleet_ceilings.index,
                "index_heavy": self._fleet_ceilings.index_heavy,
                "index_light": self._fleet_ceilings.index_light,
            },
            "ceilings": {
                "heavy_parse": self._ceilings.heavy,
                "light_parse": self._ceilings.light,
                "index": self._ceilings.index,
                "index_heavy": self._ceilings.index_heavy,
                "index_light": self._ceilings.index_light,
            },
            "lanes": lanes_health(self, effective_cpu_count()),
            **({"heavy_working_set": self._heavy_ws.as_dict()} if parse_lanes_mode() == "on" else {}),
            "limits": {pool.value: limits.get(pool) for pool in Pool},
            "in_use": in_use,
            "downstream_feedback": feedback.as_dict(),
            **({"yield_to_sandboxes": self._yield_stats()} if self._yield is not None else {}),
            "record_memory": self.memory_budget.stats(),
            "download_ahead": self.download_ahead.stats(),
            "admission": self.admission_explain(),
            "demand": {
                pool.value: {
                    "utilisation": demand[pool].utilisation(limits.get(pool), self._sample_interval),
                    "blocked_acquires": demand[pool].blocked_acquires,
                    "completions": demand[pool].completions,
                    "rate_limited_acquires": demand[pool].rate_limited_acquires,
                }
                for pool in Pool
            },
            **({"capacity": self._container.stats()} if self._container is not None else {}),
            "records": self._record_stats(),
            **({"waiting": self._waiting_stats()} if self._waiting_sources else {}),
        }

    def _record_stats(self) -> dict[str, Any]:
        """Per index pool, the limit and the reason the record controller last gave (``today_law`` while the policy raises the pool)."""
        tick = self._record
        reasons = tick.reasons if tick is not None and tick.active else {}
        return {
            "mode": self.record_mode,
            "leadSeconds": None if tick is None else round(tick.lead_seconds, 2),
            "pools": {
                pool.value: {
                    "limit": self._registry.get(pool),
                    "reason": reasons.get(pool, "static" if tick is None or not tick.active else "start"),
                }
                for pool in RECORD_POOLS
            },
        }
