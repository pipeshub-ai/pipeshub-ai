"""Pure control-law functions: no I/O, no clock reads.

Callers (``controller.py``) inject the current time and a resource snapshot
so this module is fully deterministic and unit-testable without mocking the
filesystem or the clock (plan section 6, LLD).

Constants below are deliberately conservative for a shared cgroup with an
OOM killer: an eviction/kill is unrecoverable, so shrink reacts fast and
growth ramps slowly (plan section 4).
"""
from __future__ import annotations

import logging
import math
import os
import statistics
from dataclasses import replace
from types import MappingProxyType
from typing import TYPE_CHECKING, NamedTuple

from app.modules.parsers.excel.limits import excel_document_memory_bytes
from app.services.resource_governor.models import (
    Ceilings,
    ControllerState,
    LimitRule,
    Limits,
    Pool,
    PoolDemand,
    PoolState,
    ResourceSnapshot,
    merge_cooldown_causes,
)
from app.utils.env_config import env_float as _env_float

_logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from collections.abc import Set as AbstractSet

    from app.services.resource_governor.feedback import FeedbackWindow

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


SAMPLE_INTERVAL_SECONDS = 15.0
SAMPLE_JITTER_SECONDS = 1.0

# Resident memory one heavy parse is assumed to hold. Sizes the dynamic
# heavy-parse memory gate (``heavy_memory_cap``), so a deployment whose
# documents are much larger or smaller than the assumed Docling working set
# can retune the gate without touching the CPU-derived ceiling.
HEAVY_PARSE_WORKING_SET_GB = _env_float(
    "GOVERNOR_HEAVY_PARSE_WORKING_SET_GB", 1.5, low=0.1, high=64.0
)


_HEAVY_PARSE_WORKING_SET_DEFAULT_GB = 1.5
_WARNED: set[str] = set()  # warnings already logged


def _heavy_parse_working_set_is_explicit() -> bool:
    raw = os.environ.get("GOVERNOR_HEAVY_PARSE_WORKING_SET_GB")
    return bool(raw and raw.strip()) or HEAVY_PARSE_WORKING_SET_GB != _HEAVY_PARSE_WORKING_SET_DEFAULT_GB


def heavy_parse_working_set_gb() -> float:
    """Resident GiB one heavy parse is assumed to hold.

    A ``GOVERNOR_HEAVY_PARSE_WORKING_SET_GB`` set by the operator is used exactly, even below what
    one Excel document may hold (``excel_document_memory_bytes``); that is logged once. Unset, it
    is the larger of the default and the Excel figure, so raising the Excel limits lowers the
    number of heavy parses the memory gate admits."""
    excel_gb = excel_document_memory_bytes() / 1024 ** 3
    if _heavy_parse_working_set_is_explicit():
        if HEAVY_PARSE_WORKING_SET_GB < excel_gb and "below_excel" not in _WARNED:
            _WARNED.add("below_excel")
            _logger.warning(
                "GOVERNOR_HEAVY_PARSE_WORKING_SET_GB=%.2f is below what one Excel document may hold "
                "(%.2f GiB, from EXCEL_LOAD_MAX_MB and EXCEL_MAX_TEXT_MB); the setting is used as given",
                HEAVY_PARSE_WORKING_SET_GB, excel_gb,
            )
        return HEAVY_PARSE_WORKING_SET_GB
    return max(HEAVY_PARSE_WORKING_SET_GB, excel_gb)


# The parent's own growth while a PdfPlumber parse runs (+0.10 to +0.19 GiB measured over the idle
# parent, 1.3 x the largest). It is the heavy permit's working set only where lane admission
# charges the worker's memory (``resolve_heavy_working_set``).
PDF_PARENT_WORKING_SET_GB = 0.25
DOCLING_WORKING_SET_DEFAULT_GB = 1.5


def docling_working_set_gb() -> float:
    """Resident GiB one local Docling conversion holds (``GOVERNOR_DOCLING_WORKING_SET_GB``).

    The Docling service's heavy permit and a local DOCX's excess are sized from this, never from
    the PdfPlumber figure."""
    return _env_float("GOVERNOR_DOCLING_WORKING_SET_GB", DOCLING_WORKING_SET_DEFAULT_GB, low=0.1, high=64.0)


class HeavyWorkingSet(NamedTuple):
    gb: float
    source: str  # explicit | measured | fallback | docling

    def as_dict(self) -> dict[str, object]:
        return {"gb": self.gb, "source": self.source}


def resolve_heavy_working_set(*, measured_base: bool = False, docling_gb: float | None = None) -> HeavyWorkingSet:
    """The working set a heavy permit assumes, by the order of LLD 2.22.

    1. an operator's ``GOVERNOR_HEAVY_PARSE_WORKING_SET_GB``, used exactly;
    2. the Docling service's own figure (*docling_gb*), when the caller is that service;
    3. the measured PdfPlumber parent base, only where *measured_base* says the worker's memory is
       charged by a shared lane budget;
    4. the old ``max(1.5, excel document)``.
    """
    if _heavy_parse_working_set_is_explicit():
        return HeavyWorkingSet(heavy_parse_working_set_gb(), "explicit")
    if docling_gb is not None:
        return HeavyWorkingSet(docling_gb, "docling")
    if measured_base:
        return HeavyWorkingSet(PDF_PARENT_WORKING_SET_GB, "measured")
    return HeavyWorkingSet(heavy_parse_working_set_gb(), "fallback")


# Slots per CPU per tier. A heavy parse is CPU-bound end to end (Docling
# layout analysis, OCR, LibreOffice), so one per core is the most that adds
# throughput. A light parse is milliseconds of CPU on a few KB and spends
# most of its wall time on I/O, so several per core keep the cores busy.
HEAVY_PARSE_SLOTS_PER_CPU = _env_float(
    "GOVERNOR_HEAVY_PARSE_SLOTS_PER_CPU", 1.0, low=0.1, high=32.0
)
LIGHT_PARSE_SLOTS_PER_CPU = _env_float(
    "GOVERNOR_LIGHT_PARSE_SLOTS_PER_CPU", 10.0, low=0.1, high=64.0
)

# Absolute cap on the light ceiling. 10-per-CPU is the right shape on a small
# box but keeps scaling linearly: a 48-core host would derive 480 concurrent
# light parses, which is 480 simultaneous in-flight HTTP requests to (and
# response buffers from) the parsing service. The per-CPU figure stays the
# runaway bound it was; this is the ceiling on the ceiling.
LIGHT_PARSE_MAX = int(_env_float("GOVERNOR_LIGHT_PARSE_MAX", 256, low=1, high=4096))

# CPUs withheld from the heavy-parse ceiling when a local embedding model is
# configured. The default/sentence-transformers/HuggingFace providers all run
# ``model.encode()`` on CPU in the embedding server, which every shipped
# deployment co-locates in this cgroup (EMBEDDING_SERVER_URL=localhost:8002),
# and embedding sits on the critical path of every indexed record. Sizing
# heavy off the full quota lets a Docling batch take every core and leaves
# embedding to fight it for CPU, so the reservation comes off the quota
# *before* the slot count is derived. Applied to heavy only: a light parse is
# milliseconds of CPU on a few KB, so its 10-per-CPU ceiling is a runaway
# bound rather than a claim on cores.
EMBEDDING_CPU_RESERVATION = _env_float(
    "GOVERNOR_EMBEDDING_CPU_RESERVATION", 2.0, low=0.0, high=32.0
)

# The reservation is an absolute core count, so on a small box it eats the
# heavy tier alive: 4 - 2 = 2 cores gives ceilings.heavy == floor_for(heavy)
# == 2, leaving the pool no range at all for the ramp, the demand check or
# the CPU brake to work in. Capping it as a share of the quota keeps the full
# 2 cores on any host with 8+ cores while leaving a 4-core host 3.
EMBEDDING_CPU_RESERVATION_MAX_FRACTION = 0.25

# The INDEX permit is held for a record's whole lifetime (download through
# vector upsert), most of which is *not* parsing — so the active-pipeline
# pool is wider than the parse tiers to keep the pipeline full while records
# wait on downstream services.
#
# It used to be a flat multiple of the widest parse tier
# (GOVERNOR_INDEX_SLOTS_PER_PARSE_SLOT, default 100). Because the widest tier
# is light (10/CPU), that multiplied out to 1000 slots per CPU — 4,000 on a
# 4-core box and 48,000 on a 48-core one. Every one of those admitted records
# queues somewhere downstream, and each queued record was polling Redis for a
# parse lease twice a second; a production 48-core host drove Redis to its
# 10,000-client limit that way.
#
# Each tier's in-flight budget is now a small multiple of *its own* parse
# ceiling, which is the only figure that says anything about how much
# pipeline depth that tier can actually use: enough records in flight to keep
# its parse stage fed and its post-parse stages busy, and no more. Anything
# past that is a record holding a buffer while it waits.
INDEX_HEADROOM = _env_float("GOVERNOR_INDEX_HEADROOM", 2.0, low=1.0, high=16.0)

# Per-tier clamps. The floor keeps a tiny host from serialising a tier; the
# ceiling stops a very large host deriving an in-flight budget whose buffers
# nothing can hold.
INDEX_MIN_PER_TIER = 8
INDEX_MAX_PER_TIER = int(_env_float("GOVERNOR_INDEX_MAX", 512, low=1, high=100_000))

# Total in-flight budget across both index tiers when MAX_CONCURRENT_INDEXING
# is unset. The per-tier derivation above says how deep each tier's *own*
# pipeline can usefully be; it says nothing about what the services every
# in-flight record fans out to can absorb. An index permit is mostly time
# spent waiting on parsing, embedding, the graph and the vector store, and
# each of those has a fixed pool behind it (the Neo4j driver's 100
# connections, the lease Redis pool's 32), so the width has to be bounded by
# them rather than by how many buffers this container could hold. Six per
# CPU keeps a small host's pipeline full; the absolute cap keeps the number
# of records that can be inside a graph write at once under the default
# Neo4j pool even when every one of them is. Deliberately not env-tunable:
# an operator who needs a different total sets MAX_CONCURRENT_INDEXING.
INDEX_SLOTS_PER_CPU = 6.0
INDEX_TOTAL_MIN = 24
INDEX_TOTAL_MAX = 96
# Heavy is sized first under the total, but never past this share of it:
# on a host with more cores than the cap can seat, heavy would otherwise
# derive enough to take all but light's minimum reserve, and light -- the
# tier the bulk of records fall into -- would run eight at a time.
INDEX_HEAVY_MAX_SHARE = 2.0 / 3.0

# Resident memory one in-flight record is assumed to hold — its downloaded
# buffer plus post-parse chunk/embedding state. Sizes ``index_memory_cap``
# the same way HEAVY_PARSE_WORKING_SET_GB sizes ``heavy_memory_cap``. Split by
# tier because the buffers differ by an order of magnitude: a scanned PDF and
# its rasterised pages against a few KB of Jira blocks.
INDEX_HEAVY_WORKING_SET_GB = _env_float(
    "GOVERNOR_INDEX_HEAVY_WORKING_SET_GB", 0.15, low=0.001, high=8.0
)
INDEX_LIGHT_WORKING_SET_GB = _env_float(
    "GOVERNOR_INDEX_LIGHT_WORKING_SET_GB", 0.02, low=0.001, high=8.0
)

# Overridable per-deployment (plan: "Fix 3 — Make MEM_SOFT/MEM_HARD/GROW_BAND
# configurable"): a shared-container deployment can carry a fixed baseline
# (e.g. Docling's idle model weights) that BaselineMemoryTracker
# (probe.py) may not fully net out — GOVERNOR_MEM_SOFT/HARD let an operator
# raise the thresholds directly rather than editing code, while still
# defaulting to the original conservative values everywhere else.
#
# MEM_HARD/GROW_BAND are re-clamped against MEM_SOFT *after* their own env
# read (not just via _env_float's low/high) so the invariant MEM_HARD >
# MEM_SOFT > MEM_SOFT - GROW_BAND holds even when only one of the three is
# overridden and the others fall back to their un-clamped defaults.
# Downstream brake, index pools only. An index permit is mostly time spent
# waiting on other services, so when one of them signals distress the right
# response is fewer records in flight -- CPU and memory here say nothing
# about it. A hard symptom (throttle, exhausted pool, unreachable service)
# halves the pool, the same response as a memory incident; a few timeouts
# in one sample take a quarter off (at least one), one alone is more likely
# a pathological document than a stalled dependency. Growth then waits for
# DOWNSTREAM_GROW_CONFIRM_SAMPLES clean samples, which at the 15s interval
# outlasts the Neo4j pool-acquisition timeout, so it cannot resume before a
# stall would have shown up. A pool whose mean hold time has climbed to
# DOWNSTREAM_LATENCY_HOLD_FACTOR times its low-water mark is queueing on
# something downstream and holds where it is rather than growing into it.
DOWNSTREAM_TIMEOUT_SHRINK_THRESHOLD = 2
DOWNSTREAM_TIMEOUT_SHRINK_FACTOR = 0.75
DOWNSTREAM_GROW_CONFIRM_SAMPLES = 2
DOWNSTREAM_LATENCY_HOLD_FACTOR = 2.0
# While code sandbox runs wait for memory this container shares, heavy parse
# loses one slot and the index pools a quarter per sample, down to their
# pressure floor. Growth then waits YIELD_GROW_CONFIRM_SAMPLES samples without
# the signal and resumes linearly, so indexing creeps back instead of doubling
# into the memory the runs are waiting for.
YIELD_INDEX_SHRINK_FACTOR = DOWNSTREAM_TIMEOUT_SHRINK_FACTOR
YIELD_GROW_CONFIRM_SAMPLES = 4
# One heavy parse slot is a whole working set (1.5 GiB by default), so on a
# small host regrowing it is often what sends the next run back to waiting.
# A yield that returns within YIELD_REPEAT_WINDOW_SAMPLES of heavy parse's
# holdoff running out doubles its next holdoff, up to
# YIELD_HEAVY_MAX_HOLDOFF_SAMPLES; a yield after a longer quiet spell starts
# from YIELD_GROW_CONFIRM_SAMPLES again. The index pools are cheap per permit
# and keep the short holdoff.
YIELD_REPEAT_WINDOW_SAMPLES = 16
YIELD_HEAVY_MAX_HOLDOFF_SAMPLES = 64
# Light parse is cheap; braking it would only queue cheap records.
YIELD_POOLS = frozenset({Pool.HEAVY_PARSE, Pool.INDEX_HEAVY, Pool.INDEX_LIGHT})
HOLD_EWMA_ALPHA = 0.3
HOLD_BASELINE_DRIFT = 0.05

MEM_SOFT = _env_float("GOVERNOR_MEM_SOFT", 0.70, low=0.10, high=0.95)
MEM_HARD = max(_env_float("GOVERNOR_MEM_HARD", 0.80, low=0.11, high=0.99), MEM_SOFT + 0.01)
# Default 0: heavy grows up to MEM_SOFT like light. The memory cap and
# resource-delta hold already stop a Docling batch from closing the gap
# inside one sample; this band is an optional operator tightening.
GROW_BAND = min(_env_float("GOVERNOR_GROW_BAND", 0.0, low=0.0, high=0.90), MEM_SOFT - 0.01)
GROW_CONFIRM_SAMPLES = 1
# Light used to confirm faster than heavy; both now grow on a single
# healthy+demand sample — a bad grow is caught by the next interval's
# shrink path (~15s), not a 45s proof window.
LIGHT_GROW_CONFIRM_SAMPLES = 1
SHRINK_COOLDOWN_SECONDS = 30.0
INCIDENT_COOLDOWN_SECONDS = 60.0

CPU_BRAKE_UTILISATION = 0.85
CPU_BRAKE_PRESSURE_AVG10 = 0.60
CPU_BRAKE_THROTTLED_RATIO = 0.20

HEAVY_START_INTERVAL_SECONDS = 2.0
HEAVY_START_BUCKET_CAPACITY = 2
# StartRateLimiter's *sustained* admission rate is exactly 1/interval
# (capacity only bounds burst size — see StartRateLimiter.try_consume), so a
# fixed HEAVY_START_INTERVAL_SECONDS caps admissions at 0.5/sec forever no
# matter how large a pool's ceiling is. Dividing the pool's own ceiling by
# this constant scales the sustained rate with that ceiling instead — small
# ceilings (2-12) stay close to the original conservative rate, while a
# 1000-permit ceiling yields ~50 admits/sec so real resource pressure (not
# this burst smoother) becomes the actual bottleneck.
HEAVY_START_RATE_CEILING_DIVISOR = 20.0

DEMAND_UTILISATION_THRESHOLD = 0.7
LIGHT_DEMAND_UTILISATION_THRESHOLD = 0.3

# Resource-delta thresholds for slow-start step sizing (plan section 4,
# "resource-delta probing"): how much mem/cpu moved between the previous
# grow step and this sample.
RESOURCE_DELTA_LOW = 0.05
RESOURCE_DELTA_MODERATE = 0.20

COUNT_POOL_FLOOR = 2
# Every pool is a count pool, and one grow/shrink transition moves one permit.
COUNT_POOL_STEP = 1


def _is_light_pool(pool: Pool) -> bool:
    return pool is Pool.LIGHT_PARSE


def _is_index_pool(pool: Pool) -> bool:
    """The active-pipeline pool.

    An INDEX permit is mostly pipeline width — what a record *computes* is
    gated elsewhere (parse CPU/RSS by HEAVY_PARSE/LIGHT_PARSE, embedding and
    LLM fan-out by MAX_CONCURRENT_INDEXING_LLM_CALLS). But it is not free:
    each permit holds a downloaded buffer and post-parse chunk state, so the
    pool is memory-bound even though it is not CPU-bound, and it is gated
    against live free memory like heavy is (``index_memory_cap``).

    This pool used to be excluded from the control law entirely, pinned at
    its ceiling, because adapting it from a floor of 2 cost ~45s of
    near-serial startup on every deploy. That cost came from the *floor*,
    not from adapting: ``floor_for`` now starts index at half its ceiling,
    so the pipeline is full from the first message and the memory brake
    still has somewhere to shrink into.
    """
    return pool in (Pool.INDEX_HEAVY, Pool.INDEX_LIGHT)


def _is_cpu_bound_pool(pool: Pool) -> bool:
    """Whether a permit in *pool* is a claim on CPU rather than on queue slots.

    Only HEAVY_PARSE is: Docling layout analysis, OCR and LibreOffice run
    flat out on a core for the whole permit. A light parse is milliseconds of
    CPU on a few KB, and an index permit is mostly waiting on downstream
    services. The distinction drives the CPU brake, the grow threshold, the
    confirm window and the resource-delta check — braking either cheap pool
    on CPU would throttle work that isn't causing the pressure.
    """
    return pool is Pool.HEAVY_PARSE


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _free_memory_gb(snap: ResourceSnapshot) -> float | None:
    """Memory in the cgroup not already spoken for, in GiB.

    Uses the *raw* working set, never the baseline-adjusted one: the
    question here is how much of the cgroup is physically free, and memory
    held by a co-located service is unavailable to a parse slot no matter
    which process it is attributed to.
    """
    if snap.mem_limit_bytes is None:
        return None
    resident = snap.mem_working_set_raw_bytes
    if resident is None:
        resident = snap.mem_working_set_bytes or 0
    return max(0.0, (snap.mem_limit_bytes - resident) / (1024 ** 3))


def _worker_share(total: int, worker_count: int) -> int:
    """One worker process's share of a count resolved for all of them.

    The count is floored once, for the whole cgroup, and only then split, so
    the shares add up to it rather than to N floors. Each share is floored at
    1 because a worker's gate admits into an empty pool whatever its limit;
    with more workers than the count, what holds them together to it is a
    counter they share (the cluster leases, or ``SharedSlots`` for heavy
    parses), not this.
    """
    workers = max(1, worker_count)
    return total if workers == 1 else max(1, total // workers)


def heavy_memory_cap(
    snap: ResourceSnapshot, worker_count: int = 1, working_set_gb: float | None = None
) -> int | None:
    """How many heavy parses this process's share of the *currently free*
    memory can hold, or ``None`` when the cgroup limit is unknown.

    The heavy ceiling is sized off CPU alone (``resolve_ceilings``), which
    is the right steady-state number but says nothing about whether the
    memory to run that many Docling conversions exists right now — in a
    shared container it usually doesn't at startup, and may stop existing
    mid-batch. This is the gate that holds the heavy limit below its
    ceiling until the memory is actually there. Floored at 1 so heavy
    parsing can always make forward progress (a cap of 0 would stall every
    PDF indefinitely rather than slowly).
    """
    free_gb = _free_memory_gb(snap)
    if free_gb is None:
        return None
    working_set = heavy_parse_working_set_gb() if working_set_gb is None else working_set_gb
    return _worker_share(max(1, int(free_gb / working_set)), worker_count)


def cgroup_heavy_parse_limit(
    snap: ResourceSnapshot, fleet: Ceilings, working_set_gb: float | None = None
) -> int:
    """Heavy parses the whole cgroup may run at once: the heavy budget for all
    of its worker processes, held to what free memory holds.

    The same target one process's heavy gate walks toward (``_target_for``):
    a parse already running is not counted back into free memory, and a
    smaller value never revokes one.
    """
    mem_cap = heavy_memory_cap(snap, working_set_gb=working_set_gb)
    return max(1, fleet.heavy if mem_cap is None else min(fleet.heavy, mem_cap))


def free_memory_share_bytes(snap: ResourceSnapshot, worker_count: int = 1) -> int | None:
    """One worker process's share of the memory free in the cgroup, or ``None``
    when the limit is unknown. What big records reserve from (``MemoryBudget``)."""
    free_gb = _free_memory_gb(snap)
    return None if free_gb is None else int(free_gb * 1024 ** 3) // max(1, worker_count)


def index_memory_cap(
    snap: ResourceSnapshot, pool: Pool, worker_count: int = 1
) -> int | None:
    """How many in-flight records of *pool*'s tier this process's share of
    the currently free memory can hold, or ``None`` when the cgroup limit is
    unknown.

    The index ceilings are parse-derived (``resolve_ceilings``), which says
    nothing about whether the memory to hold that many downloaded buffers
    and chunk sets exists right now. This is what lets one image size itself
    correctly on a 4-core/8 GiB host and on a 48-core/96 GiB host: on the
    former the cap binds and holds the pools well under their ceilings, on
    the latter it is far above them and never binds at all.

    Floored at ``COUNT_POOL_FLOOR`` rather than 1: unlike a heavy parse, an
    index permit is mostly waiting on downstream services, so a cap of 1
    would serialise a whole tier on a transient memory spike.
    """
    free_gb = _free_memory_gb(snap)
    if free_gb is None:
        return None
    working_set = (
        INDEX_HEAVY_WORKING_SET_GB
        if pool is Pool.INDEX_HEAVY
        else INDEX_LIGHT_WORKING_SET_GB
    )
    return _worker_share(max(COUNT_POOL_FLOOR, int(free_gb / working_set)), worker_count)


# ---------------------------------------------------------------------------
# Ceilings — resolved once at startup
# ---------------------------------------------------------------------------


def ceiling_cpus(cpu_quota: float) -> float:
    """CPUs that size ceilings: ``floor(cpu_quota)``, equal to
    ``effective_cpu_count()`` from 1 CPU up.

    Below one CPU the fraction is kept: a 0.5-CPU cgroup has always sized its
    light and index tiers off 0.5, and every ceiling is floored at 1 anyway.
    ``ResourceSnapshot.cpu_quota`` itself keeps the fraction for utilisation.
    """
    if cpu_quota < 1.0:
        return max(0.0, cpu_quota)
    return float(math.floor(cpu_quota))


def resolve_ceilings(
    snap: ResourceSnapshot,
    env_parse: int | None,
    env_index: int | None,
    worker_count: int = 1,
    *,
    reserve_embedding_cpus: bool = False,
    cells: int = 1,
    profile: str = "legacy",
) -> Ceilings:
    """Resolve operator ceilings once at startup.

    Every ceiling derives from the CPU quota and is then capped by the
    operator's ``MAX_CONCURRENT_PARSING`` / ``MAX_CONCURRENT_INDEXING``
    (``None`` means "no cap"):

    * heavy parse — ``min(heavy_cpus * HEAVY_PARSE_SLOTS_PER_CPU, env_parse)``
    * light parse —
      ``min(cpus * LIGHT_PARSE_SLOTS_PER_CPU, LIGHT_PARSE_MAX, env_parse)``
    * index, per tier — ``clamp(parse_ceiling * INDEX_HEADROOM,
      INDEX_MIN_PER_TIER, INDEX_MAX_PER_TIER)``, with the two together capped
      by ``env_index`` or, when unset, by
      ``clamp(cpus * INDEX_SLOTS_PER_CPU, INDEX_TOTAL_MIN, INDEX_TOTAL_MAX)``;
      heavy is sized first and light keeps a small reserve
    * each parse ceiling is then held to its index tier, since a parse permit
      is only ever held alongside an index permit

    Each tier's in-flight budget derives from *its own* parse ceiling because
    that is the only figure that says how much pipeline depth the tier can
    use: enough records in flight to keep its parse stage fed and its
    post-parse stages busy. A shared budget instead lets whichever tier holds
    its permits longest crowd out the other — a queue of Docling PDFs waiting
    on the handful of heavy-parse slots would hold permits that Jira or
    Confluence records could have turned over in seconds.

    ``reserve_embedding_cpus`` makes ``heavy_cpus`` the quota less the
    embedding reservation, for the deployments where embedding runs on local
    CPU in this cgroup. Because it lands on the ceiling — which every heavy
    limit is clamped to for the life of the process — those cores stay out
    of heavy's reach at every point in the ramp, not just at startup. The
    reservation is capped at ``EMBEDDING_CPU_RESERVATION_MAX_FRACTION`` of
    the quota so it cannot flatten the heavy tier on a small host.

    Memory deliberately plays no part *here*. It is not a startup constant:
    the free memory at process start (before any model is loaded, or with
    six sibling services already resident) is a poor predictor of what is
    free five minutes into a batch. Both memory-sensitive tiers — heavy,
    whose per-slot cost is measured in GiB, and index, which holds a
    downloaded buffer per permit — are instead gated against live free
    memory on every sample (``heavy_memory_cap`` / ``index_memory_cap``), so
    they hold below these ceilings exactly as long as the memory isn't there
    and no longer.

    ``worker_count > 1`` returns one worker process's share
    (``split_ceilings``), since each runs its own governor against the same
    cgroup.

    ``profile="auto"`` (``PIPESHUB_CAPACITY_PROFILE=auto``) resolves the caps from the CPU count and
    the number of ``cells`` instead (``app.capacity.ceilings``); ``legacy`` is the chain below.
    """
    if profile == "auto":
        from app.capacity.ceilings import auto_ceilings

        fleet = auto_ceilings(
            snap.cpu_quota, env_parse, env_index, cells=cells, reserve_embedding_cpus=reserve_embedding_cpus
        )
        return split_ceilings(Ceilings(*fleet.as_tuple()), worker_count)
    cpus = ceiling_cpus(snap.cpu_quota)
    reservation = min(EMBEDDING_CPU_RESERVATION, cpus * EMBEDDING_CPU_RESERVATION_MAX_FRACTION)
    heavy_cpus = max(0.0, cpus - reservation) if reserve_embedding_cpus else cpus
    # Floored at 1 throughout: a sub-1-CPU cgroup (fractional cpu.max) must
    # still be able to run one parse at a time rather than none. That floor
    # also applies once the embedding reservation has eaten the whole quota:
    # a 2-CPU container still parses one document at a time, slowly, rather
    # than stalling every PDF forever.
    parse_cap = max(1, env_parse) if env_parse is not None else None

    heavy_parse_ceiling = max(1, math.floor(heavy_cpus * HEAVY_PARSE_SLOTS_PER_CPU))
    light_parse_ceiling = max(
        1, min(math.floor(cpus * LIGHT_PARSE_SLOTS_PER_CPU), LIGHT_PARSE_MAX)
    )
    if parse_cap is not None:
        heavy_parse_ceiling = min(heavy_parse_ceiling, parse_cap)
        light_parse_ceiling = min(light_parse_ceiling, parse_cap)

    def _index_ceiling(parse_ceiling: int) -> int:
        # The floor is bounded by the ceiling as well as by the parse tier:
        # an operator who sets GOVERNOR_INDEX_MAX below INDEX_MIN_PER_TIER
        # would otherwise invert _clamp's bounds (low=8, high=1 returns 8) and
        # get 8x what they asked for. An explicit maximum wins over a floor
        # that only exists to stop a tiny host serialising a tier.
        return int(_clamp(
            math.ceil(parse_ceiling * INDEX_HEADROOM),
            min(INDEX_MIN_PER_TIER, parse_ceiling, INDEX_MAX_PER_TIER),
            INDEX_MAX_PER_TIER,
        ))

    index_heavy_ceiling = _index_ceiling(heavy_parse_ceiling)
    index_light_ceiling = _index_ceiling(light_parse_ceiling)

    # The *total* in-flight budget is what an operator reasons about and what
    # bounds downstream fan-out. MAX_CONCURRENT_INDEXING sets it explicitly;
    # otherwise it derives from the CPU quota, bounded by what the shared
    # downstream pools can take (INDEX_TOTAL_MAX).
    if env_index is not None:
        allowed = max(1, env_index)
    else:
        allowed = int(_clamp(cpus * INDEX_SLOTS_PER_CPU, INDEX_TOTAL_MIN, INDEX_TOTAL_MAX))
    if index_heavy_ceiling + index_light_ceiling > allowed:
        # Heavy is sized first. Light derives at ten slots per CPU against
        # heavy's one, so splitting the budget in proportion hands nearly all
        # of it to light and leaves heavy — the tier whose records take
        # minutes and whose parse slots are the scarce ones — a handful of
        # permits. Heavy is held to INDEX_HEAVY_MAX_SHARE of the total and
        # light keeps a small reserve, so a queue of PDFs can never take
        # every permit from records that finish in seconds; at allowed == 1
        # that reserve is zero and light collapses to nothing, so
        # ``effective_index_tier`` routes every record to heavy and the cap
        # holds exactly.
        light_reserve = min(INDEX_MIN_PER_TIER, index_light_ceiling, allowed // 2)
        heavy_cap = max(1, int(allowed * INDEX_HEAVY_MAX_SHARE))
        index_heavy_ceiling = min(index_heavy_ceiling, allowed - light_reserve, heavy_cap)
        index_light_ceiling = min(index_light_ceiling, allowed - index_heavy_ceiling)

    # A record holding a parse permit also holds an index permit, so a parse
    # ceiling above its index tier would be depth the pipeline can never
    # reach: the extra parse slots would wait on index admission forever.
    heavy_parse_ceiling = max(1, min(heavy_parse_ceiling, index_heavy_ceiling))
    light_parse_ceiling = (
        max(1, min(light_parse_ceiling, index_light_ceiling)) if index_light_ceiling else 1
    )

    return split_ceilings(
        Ceilings(
            heavy=heavy_parse_ceiling,
            light=light_parse_ceiling,
            index_heavy=index_heavy_ceiling,
            index_light=index_light_ceiling,
        ),
        worker_count,
    )


def split_ceilings(total: Ceilings, worker_count: int) -> Ceilings:
    """One worker process's share of ceilings resolved for all of them.

    Every share is floored at 1, so with more workers than slots the shares
    add up to more than ``total``; the cluster-wide leases, which are sized
    from ``total``, are what hold every worker together to it.
    """
    return Ceilings(
        heavy=_worker_share(total.heavy, worker_count),
        light=_worker_share(total.light, worker_count),
        index_heavy=_worker_share(total.index_heavy, worker_count),
        # A collapsed light tier must stay collapsed, not be resurrected to 1.
        index_light=(
            _worker_share(total.index_light, worker_count) if total.index_light else 0
        ),
    )


def start_rate_limiter_params(reference_ceiling: int) -> tuple[float, int]:
    """``(interval, capacity)`` for a pool's ``StartRateLimiter``.

    ``reference_ceiling`` is the ceiling that should drive how fast this
    pool admits new work — ``ceilings.heavy`` for ``HEAVY_PARSE``, the only
    rate-limited pool.

    The sustained rate (``1 / interval``) is ``max(1 / HEAVY_START_INTERVAL_
    SECONDS, reference_ceiling / HEAVY_START_RATE_CEILING_DIVISOR)`` —
    never slower than the original default, faster once the ceiling implies
    it should be. Capacity (burst size) scales the same way.
    """
    base_rate = 1.0 / HEAVY_START_INTERVAL_SECONDS
    scaled_rate = max(0, reference_ceiling) / HEAVY_START_RATE_CEILING_DIVISOR
    rate = max(base_rate, scaled_rate)
    capacity = max(
        HEAVY_START_BUCKET_CAPACITY, int(reference_ceiling // HEAVY_START_RATE_CEILING_DIVISOR)
    )
    return 1.0 / rate, capacity


def floor_for(pool: Pool, ceiling: int) -> int:
    """Warm-start / minimum-under-pressure limit for a pool.

    Count pools floor at ``min(2, ceiling)`` so an explicit ceiling of 1 is
    honoured exactly (never forced up to 2).

    Light parse and index both floor at half their ceiling instead: their
    per-slot cost is negligible next to a Docling working set, so ramping a
    Jira/Slack sync one permit at a time from 2 only adds latency. Half, not
    the full ceiling — a floor equal to the ceiling would leave the memory
    brake nothing to shrink. For index this half-floor is also what keeps
    the pool off the critical path at startup: it begins wide enough that
    the pipeline fills immediately, so making it adaptive does not
    reintroduce the near-serial first minute that pinning it at its ceiling
    was originally meant to avoid.
    """
    if _is_light_pool(pool) or _is_index_pool(pool):
        return min(max(COUNT_POOL_FLOOR, ceiling // 2), ceiling)
    return min(COUNT_POOL_FLOOR, ceiling)


def _index_pressure_floor(pool: Pool) -> int:
    """How many records of *pool*'s tier fit the shared minimum budget.

    The budget is ``COUNT_POOL_FLOOR`` heavy records' worth of memory, so the
    heavy tier keeps its familiar floor of 2 and the light tier gets the count
    that costs the same.
    """
    budget_gb = COUNT_POOL_FLOOR * INDEX_HEAVY_WORKING_SET_GB
    working_set = (
        INDEX_HEAVY_WORKING_SET_GB
        if pool is Pool.INDEX_HEAVY
        else INDEX_LIGHT_WORKING_SET_GB
    )
    return max(COUNT_POOL_FLOOR, int(budget_gb / working_set))


def pressure_floor(pool: Pool, ceiling: int, worker_count: int = 1) -> int:
    """Lowest limit a memory or CPU brake may shrink *pool* to.

    Distinct from ``floor_for``, which is a *warm-start* width — where the
    pool begins so it is useful from the first sample. For heavy and light
    the two coincide. For index they must not: it starts at half its ceiling
    so the pipeline fills immediately, but that figure is derived from CPU
    and says nothing about RAM, so a host whose memory cannot buffer that
    many records has to be able to shrink well past it. Without this split
    the MEM_SOFT brake clamps at the warm-start width and the pool never
    gives memory back.

    The index floors are expressed in *memory*, not in a flat count. A flat
    floor of 2 is the right depth for the heavy tier, whose records hold
    ~``INDEX_HEAVY_WORKING_SET_GB`` each — but applying the same 2 to light
    records, which this module already assumes cost 7.5x less, throws away an
    order of magnitude of throughput while saving no memory at all. Both tiers
    now floor at whatever number of *their own* records fits the same budget,
    so a memory-starved node still turns over a useful number of the cheap
    ones while heavy is held to a couple. That budget is the cgroup's, so with
    ``worker_count`` workers each one floors at its share of it.
    """
    if _is_index_pool(pool):
        # Never above the warm-start width: brakes only ever reduce a limit, so
        # a floor above where the pool starts would let one *raise* it. On a
        # ceiling small enough for that to bind, the two coincide and the pool
        # simply has no room to shrink.
        return min(
            _worker_share(_index_pressure_floor(pool), worker_count),
            floor_for(pool, ceiling),
        )
    return floor_for(pool, ceiling)


def warm_start_limits(ceilings: Ceilings) -> Limits:
    """Starting limits: every adapted pool begins at its conservative floor
    and ramps toward its ceiling as samples prove the headroom is real. The
    cheap count pools (light, index) start at half theirs, which is wide
    enough that the pipeline fills immediately.

    An explicit ``MAX_CONCURRENT_*`` used to start *at* the ceiling, on the
    grounds that the operator had expressed informed intent. But a limit only
    bounds new admissions — the governor cannot revoke a permit it already
    granted — so starting wide open lets the first burst commit more memory
    than the cgroup can hold before the first sample even runs, and the OOM
    killer wins that race (``MAX_CONCURRENT_PARSING=1000`` admitted a
    thousand Docling parses and took the container down). An explicit value
    still raises the ceiling the ramp climbs toward; it no longer skips the
    ramp.
    """
    return Limits(values={
        Pool.HEAVY_PARSE: floor_for(Pool.HEAVY_PARSE, ceilings.heavy),
        Pool.LIGHT_PARSE: floor_for(Pool.LIGHT_PARSE, ceilings.light),
        Pool.INDEX_HEAVY: floor_for(Pool.INDEX_HEAVY, ceilings.index_heavy),
        Pool.INDEX_LIGHT: floor_for(Pool.INDEX_LIGHT, ceilings.index_light),
    })


def start_limits(
    snap: ResourceSnapshot,
    ceilings: Ceilings,
    worker_count: int = 1,
    heavy_working_set_gb: float | None = None,
) -> Limits:
    """Where a process's pools begin, from the reading it takes at start.

    A start below ``MEM_SOFT`` (or one whose pressure is unknown) is exactly
    ``warm_start_limits``: the half-ceiling start of the index pools is
    deliberate, so the pipeline fills at once. A start that already reads
    ``MEM_SOFT`` or more (a restart into a container another service has
    filled, or one that was just killed for memory) must not commit that width
    before the first sample: a limit only bounds new admissions, so work
    admitted at the warm width is never recalled. There the index pools begin
    at ``pressure_floor`` and the parse pools at what free memory can hold
    now. Growth from there is the ordinary growth, which needs pressure under
    ``MEM_SOFT``.
    """
    warm = warm_start_limits(ceilings)
    pressure = snap.mem_pressure_raw
    if pressure is None or pressure < MEM_SOFT:
        return warm
    values: dict[Pool, int] = {}
    for pool in Pool:
        start = warm.get(pool)
        if _is_index_pool(pool):
            start = min(start, pressure_floor(pool, ceiling_for(pool, ceilings), worker_count))
        else:
            start = min(start, _target_for(pool, snap, ceilings, worker_count, heavy_working_set_gb))
        values[pool] = start if warm.get(pool) == 0 else max(1, start)  # a pool with no room at all (ceiling 0) stays 0
    return Limits(values=values)


def start_state(start: Limits, warm: Limits) -> ControllerState:
    """The pools' state at start: a pool that began below its warm width (a hot start) grows by the linear step, not by slow start.

    Slow start doubles (1, 2, 4, ...) and is sized for a pool that has just been shrunk with its records' memory already
    landed. A pool that began narrow because the container was already full has admitted too little yet for its growth to have
    been measured: doubling from 2 passes the width the container can hold before the records it admitted show in the memory
    reading. It widens one step per sample, as a pool does after slow start, until the policy shrinks it and re-arms slow
    start. A pool at its warm width starts as it always did.
    """
    return ControllerState(pools={
        pool: PoolState(in_slow_start=False, linear_start=True) if start.get(pool) < warm.get(pool) else PoolState() for pool in Pool
    })


def startup_brake(
    current: Limits,
    snap: ResourceSnapshot,
    ceilings: Ceilings,
    now: float,
    interval: float,
    worker_count: int = 1,
    heavy_working_set_gb: float | None = None,
) -> Limits:
    """What the memory rules alone would shrink each pool to, for the looks the governor takes before its first full
    sample.

    Each pool goes through ``_next_pool_limit`` itself, so the figure is the one a full sample would shrink it to (the
    same rules and steps), with nothing else in play: no demand, no feedback, no CPU reading (a reading over a third of an
    interval says little) and no host yield, and no pool is raised. Only the limits come back. The caller holds them
    down until the first full sample and then decides from the limits it had before the looks (see
    ``ResourceGovernor._startup_brake_once``), so the looks change no state and the full sample decides exactly as it
    would have without them, with one exception: a memory incident reported for the heavy-parse pool in between discards
    that pool's saved limit (newer evidence wins). Otherwise no pool is ever wider than today's loop would have left it,
    and a pool a look shrank is never grown from a lower base than the policy itself has.
    """
    sterile = replace(snap, cpu_utilisation=None, cpu_throttled_ratio=None, cpu_pressure=None)
    state = ControllerState.initial()
    return Limits(values={
        pool: min(current.get(pool), _next_pool_limit(
            pool, current.get(pool), sterile, ceilings, state.get(pool), PoolDemand.empty(), now, interval, None,
            worker_count, heavy_working_set_gb, host_yield=False, may_raise=False,
        )[0])
        for pool in Pool
    })


def ceiling_for(pool: Pool, ceilings: Ceilings) -> int:
    return {
        Pool.HEAVY_PARSE: ceilings.heavy,
        Pool.LIGHT_PARSE: ceilings.light,
        Pool.INDEX_HEAVY: ceilings.index_heavy,
        Pool.INDEX_LIGHT: ceilings.index_light,
    }[pool]


def _target_for(
    pool: Pool,
    snap: ResourceSnapshot,
    ceilings: Ceilings,
    worker_count: int = 1,
    heavy_working_set_gb: float | None = None,
) -> int:
    """Section 4 "Targets per sample" — the value growth ramps toward, never
    a value jumped to directly."""
    if pool is Pool.HEAVY_PARSE:
        mem_cap = heavy_memory_cap(snap, worker_count, heavy_working_set_gb)
        bound = ceilings.heavy if mem_cap is None else min(ceilings.heavy, mem_cap)
        # Clamped to 1, not to floor_for: the memory gate must be able to
        # hold heavy *below* its warm-start floor when the cgroup genuinely
        # cannot hold that many concurrent Docling working sets.
        return int(_clamp(bound, 1, ceilings.heavy))

    if pool is Pool.LIGHT_PARSE:
        # Not derived from heavy_target — see plan section 4.2. This is a
        # runaway bound, not a throughput throttle, so it's simply the
        # ceiling.
        return ceilings.light

    if _is_index_pool(pool):
        # Same shape as heavy, different working set: an index permit holds a
        # downloaded buffer and its chunk/embedding state rather than a
        # Docling conversion. Clamped to ``pressure_floor``, the same bound the
        # brakes below respect — the memory gate has to be able to hold the
        # pool well under its *warm-start* width (that figure is CPU-derived
        # and says nothing about RAM), but not under the floor, or the two
        # paths disagree about how far down is too far and the walk-down
        # quietly undercuts the brake.
        ceiling = ceiling_for(pool, ceilings)
        mem_cap = index_memory_cap(snap, pool, worker_count)
        bound = ceiling if mem_cap is None else min(ceiling, mem_cap)
        return int(_clamp(bound, pressure_floor(pool, ceiling, worker_count), ceiling))

    raise AssertionError(f"unhandled pool {pool!r}")  # exhaustive over Pool StrEnum


def memory_target(
    pool: Pool, snap: ResourceSnapshot, ceilings: Ceilings, worker_count: int = 1, heavy_working_set_gb: float | None = None,
) -> int:
    """The most records *pool* may hold by the memory rules right now (the value the policy's growth ramps toward)."""
    return _target_for(pool, snap, ceilings, worker_count, heavy_working_set_gb)


#: The rules under which the policy itself holds an index pool's growth for a reason that outlives a sample; the record-concurrency
#: controller holds with it, under the rule's name.
GROW_HOLD_RULES = frozenset({
    LimitRule.CONFIRMING, LimitRule.DOWNSTREAM_HOLDOFF, LimitRule.LATENCY_HOLD, LimitRule.YIELD_HOLDOFF, LimitRule.PRESSURE_UNKNOWN,
})


def growth_hold(rule: LimitRule) -> str | None:
    """The reason the policy holds growth after a sample that ended in *rule*, or ``None`` when it does not hold."""
    return rule.value if rule in GROW_HOLD_RULES else None


def _growth_step(
    pool: Pool, ceiling: int, state: PoolState, snap: ResourceSnapshot,
) -> tuple[int, PoolState]:
    """Size one grow transition, TCP-slow-start style (plan section 4).

    Returns ``(step, updated_state)``. A ``step`` of ``0`` means "hold this
    round" — the caller must not advance the limit, only persist the state.

    A pool that has already exited slow start (``in_slow_start=False``)
    uses the fixed linear step unconditionally — having exited means a
    previous grow already found the knee of the resource-usage curve for
    this pool.

    While in slow start, the step doubles on every grow whose resource
    impact (vs. the snapshot recorded at the *previous* grow) was small,
    giving convergence to the true capacity in ``O(log2(ceiling))``
    intervals instead of ``O(ceiling)``. A moderate-impact grow switches
    permanently to linear probing for this pool (until a future shrink
    re-arms slow start). A large-impact grow holds without abandoning slow
    start — a single noisy sample shouldn't discard already-confirmed
    headroom, so the next healthy sample can resume doubling from the same
    step.
    """
    if not state.in_slow_start:
        return COUNT_POOL_STEP, state

    # A light parse or an in-flight record costs noise next to a co-located
    # heavy parse; a process-wide mem/cpu delta would otherwise freeze those
    # pools whenever Docling happens to allocate in the same interval. Their
    # own memory bound is index_memory_cap / the MEM_SOFT brake, not this.
    if _is_cpu_bound_pool(pool):
        prev_mem = state.prev_grow_mem_pressure
        mem_now = snap.mem_pressure
        if prev_mem is not None and mem_now is not None:
            prev_cpu = state.prev_grow_cpu_utilisation
            cpu_now = snap.cpu_utilisation
            mem_delta = abs(mem_now - prev_mem)
            # Cannot prove a CPU delta without both samples — treat as "no
            # evidence of impact" rather than assuming 0% or 100% (models.py
            # convention: unknown is never treated as a provable zero, but here
            # it must not veto growth either, so it simply drops out of the
            # max()).
            cpu_delta = abs(cpu_now - prev_cpu) if (cpu_now is not None and prev_cpu is not None) else 0.0
            impact = max(mem_delta, cpu_delta)

            if impact >= RESOURCE_DELTA_MODERATE:
                return 0, state
            if impact >= RESOURCE_DELTA_LOW:
                return COUNT_POOL_STEP, replace(state, in_slow_start=False, slow_start_step=1)

    used_step = state.slow_start_step
    next_step = min(used_step * 2, max(1, ceiling))
    return used_step, replace(state, slow_start_step=next_step)


def _record_grow(state: PoolState, snap: ResourceSnapshot) -> PoolState:
    """Baseline the resource snapshot at a successful grow, for the next
    ``_growth_step`` delta comparison."""
    return replace(
        state,
        prev_grow_mem_pressure=snap.mem_pressure,
        prev_grow_cpu_utilisation=snap.cpu_utilisation,
    )


def _reset_for_shrink(state: PoolState, *, cooldown_until: float) -> PoolState:
    """Any shrink clears slow-start memory: the resource baseline it was
    comparing against no longer describes this pool (the limit just moved),
    and fast exponential recovery back toward the last healthy level is
    preferable to a linear +1/interval crawl (plan section 4, "Reset to
    slow-start").
    """
    return replace(
        state,
        healthy_streak=0,
        cooldown_until=cooldown_until,
        in_slow_start=True,
        slow_start_step=1,
        prev_grow_mem_pressure=None,
        prev_grow_cpu_utilisation=None,
    )


_SHRINK_CAUSE: dict[LimitRule, str] = {
    LimitRule.MEM_HARD: "memory",
    LimitRule.MEM_SOFT: "memory",
    LimitRule.MEM_TARGET: "memory",
    LimitRule.CPU: "cpu",
    LimitRule.DOWNSTREAM: "downstream",
    LimitRule.HOST_YIELD: "host_yield",
}
# Hold rules that say nothing once the pool sits at its ceiling.
_GROWTH_HOLDS = frozenset(
    {LimitRule.GROW, LimitRule.NO_DEMAND, LimitRule.CONFIRMING, LimitRule.RESOURCE_DELTA, LimitRule.GROW_BAND}
)


def _with_rule(
    state: PoolState,
    rule: LimitRule,
    now: float,
    *,
    limit: int,
    ceiling: int,
    causes: tuple[tuple[str, float], ...] = (),
    services: tuple[str, ...] | None = None,
) -> PoolState:
    """*state* tagged with the rule that produced *limit* (observability only).

    A pool with no room at all reads ``collapsed``, and one at its ceiling reads ``at_ceiling``
    where the rule is only a growth hold, so a reader never sees "confirming" on a pool that
    has nothing left to grow into.
    """
    if ceiling <= 0:
        rule = LimitRule.COLLAPSED
    elif limit >= ceiling and rule in _GROWTH_HOLDS:
        rule = LimitRule.AT_CEILING
    tagged = replace(
        state,
        rule=rule,
        rule_since=state.rule_since if state.rule is rule and state.rule_since is not None else now,
        cooldown_causes=merge_cooldown_causes(state.cooldown_causes, causes, now),
        rule_services=state.rule_services if services is None else services,
    )
    # Service names belong to the downstream restriction: once the rule is something else and that cooldown
    # has closed, a pool that grows or holds names none.
    return replace(tagged, rule_services=tagged.active_services(now))


def _feedback_services(feedback: FeedbackWindow) -> tuple[str, ...]:
    return tuple(
        sorted({*feedback.throttles, *feedback.pool_exhaustions, *feedback.unavailable, *feedback.timeouts})
    )


def _target_shrink_step(pool: Pool, current: int, target: int) -> int:
    """How fast a pool walks down to a memory-derived target below it.

    Heavy steps by one: its ceiling is one slot per CPU, so the gap is small
    and a single sample of overshoot costs one Docling working set.

    Index halves the gap instead. Its ceiling scales into the hundreds, so
    closing a gap of 400 at one permit per ~15s sample would leave the
    container over-committed for well over an hour — on the small hosts
    where the cap actually binds, that is the whole batch. Halving converges
    in O(log) samples and cannot overshoot, because the caller floors the
    result at ``target``.
    """
    if _is_index_pool(pool):
        return max(COUNT_POOL_STEP, math.ceil((current - target) / 2))
    return COUNT_POOL_STEP


def _cpu_brake_active(snap: ResourceSnapshot) -> bool:
    """Independent of memory pressure — a CPU-bound host must shrink even
    when RAM is fine."""
    if snap.cpu_utilisation is not None and snap.cpu_utilisation > CPU_BRAKE_UTILISATION:
        return True
    if snap.cpu_pressure is not None and snap.cpu_pressure > CPU_BRAKE_PRESSURE_AVG10:
        return True
    if snap.cpu_throttled_ratio is not None and snap.cpu_throttled_ratio > CPU_BRAKE_THROTTLED_RATIO:
        return True
    return False


def _all_slow(holds: tuple[float, ...], threshold: float) -> bool:
    return bool(holds) and all(hold > threshold for hold in holds)


def _track_hold_time(state: PoolState, demand: PoolDemand) -> PoolState:
    """Fold this sample's typical permit hold time into the pool's EWMA and
    low-water baseline. The baseline drifts toward the EWMA by a small
    fraction of the gap each sample, so a workload that is simply slower
    than the one before it becomes the new normal within a few minutes
    instead of pinning growth for the life of the process.

    When holders report how long each permit was held
    (``PoolDemand.hold_seconds_by_sample``), each sample's new holds are
    judged against the baseline. A hold over ``DOWNSTREAM_LATENCY_HOLD_FACTOR``
    times the baseline is slow.

    - Any of the sample's holds is fast: the median of the fast ones feeds
      the EWMA. The few slow ones are large records, not a slow pool: pull
      requests holding a permit for ten minutes beside chat messages that
      take fifteen seconds. Read by the mean, ``permit_seconds /
      completions``, they look exactly like a slowdown and stop the pool
      growing for as long as they run.
    - Every hold is slow, in this sample and in the previous one: every
      record is slowing down. The EWMA goes straight to the median of the
      slow holds, so the hold engages on that sample, before slow start has
      doubled the pool, however few permits each sample releases.
    - Every hold is slow but some of the previous sample's were not:
      possibly a batch of large records finishing together. Nothing changes until the next
      sample says which it is.

    The mean is still used when no hold times were reported at all."""
    if demand.completions <= 0:
        return state
    samples = demand.hold_seconds_by_sample
    if not any(samples):
        mean_hold = demand.permit_seconds / demand.completions
        return _fold_hold(state, mean_hold)
    current = samples[-1]
    if not current:
        return state
    if not state.hold_baseline:
        return _fold_hold(state, statistics.median(current))

    threshold = DOWNSTREAM_LATENCY_HOLD_FACTOR * state.hold_baseline
    if not _all_slow(current, threshold):
        return _fold_hold(
            state, statistics.median([hold for hold in current if hold <= threshold])
        )
    previous = next((sample for sample in reversed(samples[:-1]) if sample), ())
    if not previous or not _all_slow(previous, threshold):
        return state
    slow_median = statistics.median(current)
    return _fold_hold(
        state, slow_median, ewma=max(slow_median, state.hold_ewma or 0.0)
    )


def _fold_hold(
    state: PoolState, hold: float, *, ewma: float | None = None
) -> PoolState:
    """Move the EWMA toward *hold* (or set it to *ewma*), then let the
    baseline drift toward it."""
    if ewma is None:
        ewma = (
            hold
            if state.hold_ewma is None
            else HOLD_EWMA_ALPHA * hold + (1.0 - HOLD_EWMA_ALPHA) * state.hold_ewma
        )
    if state.hold_baseline is None:
        baseline = ewma
    else:
        drifted = state.hold_baseline + (ewma - state.hold_baseline) * HOLD_BASELINE_DRIFT
        baseline = min(ewma, drifted)
    return replace(state, hold_ewma=ewma, hold_baseline=baseline)


def _latency_hold(state: PoolState) -> bool:
    if state.hold_ewma is None or not state.hold_baseline:
        return False
    return state.hold_ewma > DOWNSTREAM_LATENCY_HOLD_FACTOR * state.hold_baseline


# A reporter only one index tier calls. Docling parses PDF-route records, which classify heavy unless their extension
# and mime disagree: narrowing the light pool for its outage takes no load off it and only queues Jira/Slack records.
# Every other reporter is called by both tiers.
SERVICE_POOL: Mapping[str, Pool] = MappingProxyType({"DoclingService": Pool.INDEX_HEAVY})


def _feedback_for(pool: Pool, feedback: FeedbackWindow) -> FeedbackWindow:
    """What *pool* is braked by: the window minus the services only the other tier calls."""
    return feedback.without({name for name, owner in SERVICE_POOL.items() if owner is not pool})


def _downstream_shrink_target(
    current: int, floor: int, feedback: FeedbackWindow
) -> tuple[int | None, bool]:
    """``(shrink_to, incident)`` the downstream window asks for, if any."""
    if feedback.incident:
        return min(current, max(floor, current // 2)), True
    if feedback.timeout_count >= DOWNSTREAM_TIMEOUT_SHRINK_THRESHOLD:
        return min(current, max(floor, _scaled_shrink(current, DOWNSTREAM_TIMEOUT_SHRINK_FACTOR))), False
    return None, False


def _scaled_shrink(current: int, factor: float) -> int:
    """``current`` scaled by *factor*, at least one lower: a pool of 3 would otherwise stay at ceil(3 x 0.75) = 3."""
    return min(current - 1, math.ceil(current * factor))


def _yield_shrink_target(pool: Pool, current: int, floor: int) -> int:
    step_to = (
        _scaled_shrink(current, YIELD_INDEX_SHRINK_FACTOR) if _is_index_pool(pool) else current - COUNT_POOL_STEP
    )
    return min(current, max(floor, step_to))


def _yield_holdoff(pool: Pool, state: PoolState, now: float, interval: float) -> int:
    """The growth holdoff a yielding sample sets for *pool*."""
    last = state.yield_holdoff_set
    if pool is not Pool.HEAVY_PARSE or not last:
        return YIELD_GROW_CONFIRM_SAMPLES
    if state.yield_holdoff > 0:
        # The same episode, or a yield back before growth resumed: indexing
        # did not grow into it, so it is no reason to hold longer.
        return last
    released = state.yield_released_at
    if released is not None and now - released <= YIELD_REPEAT_WINDOW_SAMPLES * interval:
        return min(2 * last, YIELD_HEAVY_MAX_HOLDOFF_SAMPLES)
    return YIELD_GROW_CONFIRM_SAMPLES


def _next_pool_limit(
    pool: Pool,
    current: int,
    snap: ResourceSnapshot,
    ceilings: Ceilings,
    state: PoolState,
    demand: PoolDemand,
    now: float,
    interval: float,
    feedback: FeedbackWindow | None = None,
    worker_count: int = 1,
    heavy_working_set_gb: float | None = None,
    *,
    host_yield: bool = False,
    may_raise: bool = True,
    throttles_handled: bool = False,
) -> tuple[int, PoolState]:
    ceiling = ceiling_for(pool, ceilings)
    floor = pressure_floor(pool, ceiling, worker_count)
    shrink_step = COUNT_POOL_STEP
    target = _target_for(pool, snap, ceilings, worker_count, heavy_working_set_gb)
    pressure = snap.mem_pressure
    # Asymmetric on purpose: shrink on the cgroup's true occupancy, grow on
    # the baseline-credited reading. Braking on the credited reading pushes
    # the effective MEM_SOFT/MEM_HARD trip points up by the baseline's share
    # of the limit (a 3GiB baseline in a 12GiB container turns 70%/80% into
    # 78%/85% real), which leaves too little headroom for the brake to matter:
    # one Docling batch can cover the remaining gap well inside a sample
    # interval, and an OOM kill is unrecoverable. Growth still needs the
    # credit — see ResourceSnapshot.mem_pressure_raw.
    brake_pressure = snap.mem_pressure_raw
    cooling_down = now < state.cooldown_until

    # CPU brake is for CPU-bound heavy work. Light parses and in-flight
    # records are not, and shrinking them because Docling is saturating cores
    # only queues cheap Jira/Slack work behind a problem they are not causing.
    cpu_brake = _is_cpu_bound_pool(pool) and _cpu_brake_active(snap)

    # The downstream brake is for the index pools: they are what fans out to
    # the services that reported, and the parse pools sit *behind* an index
    # permit, so narrowing index alone is what reduces the load.
    downstream = _feedback_for(pool, feedback) if _is_index_pool(pool) and feedback is not None else None
    if throttles_handled and downstream is not None:
        downstream = downstream.without_throttles()  # another controller reacts to this pool's throttles
    # The holdoff is judged on its value *entering* this sample, so a clean
    # window counts toward growth only from the next sample on: two clean
    # samples means two full intervals with no symptoms before the pool grows.
    downstream_holdoff = state.downstream_holdoff
    if _is_index_pool(pool):
        state = _track_hold_time(state, demand)
        if downstream is None or downstream.is_empty:
            state = replace(state, downstream_holdoff=max(0, downstream_holdoff - 1))
    # Judged on its value entering the sample, like the downstream holdoff.
    yield_holdoff = state.yield_holdoff
    yielding = host_yield and pool in YIELD_POOLS
    if not host_yield and yield_holdoff:
        state = replace(
            state, yield_holdoff=yield_holdoff - 1,
            yield_released_at=now if yield_holdoff == 1 else state.yield_released_at,
        )

    # Collect every shrink rule that applies this sample and take the
    # tightest. Each rule ends in ``min(current, ...)``: the floor is a lower
    # bound for a brake, never a level to jump up to. The memory target can
    # already have held a pool under its floor, and a brake that lifted it
    # back (1 -> 2 -> 1 -> 2 for heavy parse) would admit another working set
    # on every other sample. A rule that lands on ``current`` is a hold that
    # still resets the grow state and starts the cooldown. Rules that fire together are describing one shortage from
    # different angles, so honouring only the gentler one would leave the
    # container over-committed for another whole interval.
    # Each candidate carries the rule that asked for it, so the binding one (the
    # smallest target; the first listed on a tie) is what the pool reports.
    candidates: list[tuple[int, LimitRule]] = []
    incident = False

    if brake_pressure is not None and brake_pressure >= MEM_HARD:
        candidates.append((min(current, max(floor, current // 2)), LimitRule.MEM_HARD))
        incident = True
    elif brake_pressure is not None and brake_pressure >= MEM_SOFT:
        candidates.append((min(current, max(floor, current - shrink_step)), LimitRule.MEM_SOFT))
    elif cpu_brake:
        candidates.append((min(current, max(floor, current - shrink_step)), LimitRule.CPU))

    downstream_shrink = False
    downstream_incident = False
    if downstream is not None:
        wanted, downstream_incident = _downstream_shrink_target(current, floor, downstream)
        if wanted is not None:
            downstream_shrink = True
            incident = incident or downstream_incident
            candidates.append((wanted, LimitRule.DOWNSTREAM))

    # Heavy and index both have a target that live free memory can pull below
    # the ceiling (_target_for). Overall pressure can sit well under MEM_SOFT
    # while what's left is still too small for another Docling working set or
    # another in-flight record, so this walks the limit down to what memory
    # can actually hold without waiting for a brake that, by definition, only
    # trips once it is nearly too late. Light is unaffected: its target is
    # always the ceiling, so this can never fire for it.
    if current > target:
        walked = max(target, current - _target_shrink_step(pool, current, target))
        candidates.append((walked, LimitRule.MEM_TARGET))

    if yielding:
        candidates.append((_yield_shrink_target(pool, current, floor), LimitRule.HOST_YIELD))

    if candidates:
        shrink_to, binding = min(candidates, key=lambda c: c[0])
        # An incident cooldown is assigned outright rather than max()'d: it is
        # the longer of the two windows, and it starts from this sample.
        cooldown_until = (
            now + INCIDENT_COOLDOWN_SECONDS
            if incident
            else max(state.cooldown_until, now + SHRINK_COOLDOWN_SECONDS)
        )
        next_state = _reset_for_shrink(state, cooldown_until=cooldown_until)
        if state.linear_start and shrink_to >= current:
            # A hold at the floor shrinks nothing, so it must not re-arm slow start for a pool that began narrow: after
            # relief it would double (2, 3, 5, 8) and out-run the records it admitted, whose memory has not landed yet.
            next_state = replace(next_state, in_slow_start=False, slow_start_step=state.slow_start_step)
        elif state.linear_start:
            next_state = replace(next_state, linear_start=False)  # a real shrink: slow start is re-armed as always
        if downstream_shrink:
            next_state = replace(next_state, downstream_holdoff=DOWNSTREAM_GROW_CONFIRM_SAMPLES)
        if yielding:
            holdoff = _yield_holdoff(pool, state, now, interval)
            next_state = replace(
                next_state, yield_holdoff=holdoff, yield_holdoff_set=holdoff, in_slow_start=False,
            )
        # Every rule that fired starts a cooldown of its own: an incident-class rule runs the longer window.
        # The binding rule is listed last, so it is the one named when windows end together.
        fired = [rule for _, rule in candidates if rule is not binding] + [binding]
        causes = tuple(
            (
                _SHRINK_CAUSE[rule],
                now
                + (
                    INCIDENT_COOLDOWN_SECONDS
                    if rule is LimitRule.MEM_HARD or (rule is LimitRule.DOWNSTREAM and downstream_incident)
                    else SHRINK_COOLDOWN_SECONDS
                ),
            )
            for rule in fired
        )
        return shrink_to, _with_rule(
            next_state, binding, now, limit=shrink_to, ceiling=ceiling, causes=causes,
            services=_feedback_services(downstream) if downstream_shrink and downstream else None,
        )

    if pressure is None:
        # Cannot prove there is memory headroom to grow into — freeze.
        # (The CPU brake above still applies independently of this branch.)
        return current, _with_rule(
            replace(state, healthy_streak=0), LimitRule.PRESSURE_UNKNOWN, now, limit=current, ceiling=ceiling
        )

    # Every tier grows up to MEM_SOFT. GROW_BAND (default 0) is an optional
    # extra margin on heavy only. The cheap count pools (light, index) also
    # confirm faster and on weaker demand, because a permit they leave unused
    # costs a queued record rather than a committed GiB.
    cpu_bound = _is_cpu_bound_pool(pool)
    grow_threshold = MEM_SOFT - GROW_BAND if cpu_bound else MEM_SOFT
    confirm_samples = GROW_CONFIRM_SAMPLES if cpu_bound else LIGHT_GROW_CONFIRM_SAMPLES
    demand_threshold = (
        DEMAND_UTILISATION_THRESHOLD if cpu_bound else LIGHT_DEMAND_UTILISATION_THRESHOLD
    )
    downstream_hold = _is_index_pool(pool) and (downstream_holdoff > 0 or _latency_hold(state))
    grow_hold = downstream_hold or yield_holdoff > 0
    if pressure < grow_threshold and not cooling_down:
        healthy_streak = state.healthy_streak + 1
        if (
            healthy_streak >= confirm_samples
            and not grow_hold
            and demand.has_demand(current, interval, threshold=demand_threshold)
        ):
            next_state = replace(state, healthy_streak=healthy_streak)
            if not may_raise:
                # The record-concurrency controller raises this pool; the policy keeps its brakes, cooldowns and holds.
                return current, _with_rule(next_state, LimitRule.RECORD_CONTROL, now, limit=current, ceiling=ceiling)
            grow_step, grow_state = _growth_step(pool, ceiling, next_state, snap)
            if grow_step <= 0:
                # Large resource impact from the last grow — hold this
                # round without abandoning slow start.
                return current, _with_rule(grow_state, LimitRule.RESOURCE_DELTA, now, limit=current, ceiling=ceiling)
            wanted = current + grow_step
            grown = min(target, wanted)
            # A grow that free memory clips short of the ceiling is a memory hold, not growth.
            clipped = wanted > target and target < ceiling
            return grown, _with_rule(
                _record_grow(grow_state, snap), LimitRule.MEM_TARGET if clipped else LimitRule.GROW,
                now, limit=grown, ceiling=ceiling,
            )
        if healthy_streak < confirm_samples:
            held = LimitRule.CONFIRMING
        elif downstream_hold:
            held = LimitRule.DOWNSTREAM_HOLDOFF if downstream_holdoff > 0 else LimitRule.LATENCY_HOLD
        elif yield_holdoff > 0:
            held = LimitRule.YIELD_HOLDOFF
        else:
            held = LimitRule.NO_DEMAND
        return current, _with_rule(
            replace(state, healthy_streak=healthy_streak), held, now, limit=current, ceiling=ceiling
        )

    # Pressure is fine but not yet confirmed-healthy, or still cooling down.
    return current, _with_rule(
        replace(state, healthy_streak=0 if cooling_down else state.healthy_streak),
        LimitRule.COOLDOWN if cooling_down else LimitRule.GROW_BAND,
        now,
        limit=current,
        ceiling=ceiling,
    )


def next_limits(
    current: Limits,
    snap: ResourceSnapshot,
    ceilings: Ceilings,
    state: ControllerState,
    demand: Mapping[Pool, PoolDemand],
    now: float,
    interval: float = SAMPLE_INTERVAL_SECONDS,
    feedback: FeedbackWindow | None = None,
    worker_count: int = 1,
    heavy_working_set_gb: float | None = None,
    *,
    host_yield: bool = False,
    record_controlled: AbstractSet[Pool] = frozenset(),
    throttles_handled: AbstractSet[Pool] = frozenset(),
) -> tuple[Limits, ControllerState]:
    """Advance every pool's limit by at most one step toward its target.

    ``feedback`` is what downstream services reported since the last sample
    (``DownstreamFeedback.drain``); it only ever shrinks or holds the index
    pools. ``host_yield`` says code sandbox runs are waiting for memory this
    container shares: heavy parse and the index pools shrink toward their
    pressure floor and hold growth for a while after it clears (heavy parse
    longer each time the yield soon comes back).
    ``worker_count`` is how many processes share the cgroup's free
    memory, and ``ceilings`` must be one process's share of the budget. Pure
    and deterministic given its inputs — the caller supplies ``now`` and the
    sampled ``demand`` so this can be exercised in tests without a clock or
    a running event loop.

    ``throttles_handled`` names the pools whose throttles another controller reacts to (the record tick stepped them since the last
    sample): their downstream window loses its throttles, so one throttle is answered once. Exhausted pools and unavailable
    services still halve them.

    ``record_controlled`` names the pools some other controller raises (the record-concurrency controller owns the index pools it has
    signals for): they keep every shrink, cooldown and hold but never grow here.
    """
    new_values: dict[Pool, int] = {}
    new_states: dict[Pool, PoolState] = {}
    for pool in Pool:
        pool_demand = demand.get(pool, PoolDemand.empty())
        new_limit, new_state = _next_pool_limit(
            pool, current.get(pool), snap, ceilings, state.get(pool), pool_demand, now, interval,
            feedback=feedback, worker_count=worker_count, heavy_working_set_gb=heavy_working_set_gb,
            host_yield=host_yield, may_raise=pool not in record_controlled, throttles_handled=pool in throttles_handled,
        )
        new_values[pool] = new_limit
        new_states[pool] = new_state
    return Limits(values=new_values), ControllerState(pools=new_states)
