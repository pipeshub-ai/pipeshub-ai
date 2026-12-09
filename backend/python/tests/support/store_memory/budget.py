"""The reference model of the graph store's memory budget, derived from the container it runs in. Test support: no product code imports it;
the container runs ``deployment/docker-compose/neo4j/memory-entrypoint.sh``, which tests hold to this model.

A pure function (no I/O): the container's memory limit and the operator's overrides in, the JVM and page-cache sizes
out, or a ``BudgetError`` that says why the container cannot run the store. Sizes are whole MiB.

    R = N(L, cpus) + 10% of L       native memory (a sum of capped terms, below), and 10% of the container left free
    D = clamp(5% of L, 64Mi, 512Mi) direct memory (MaxDirectMemorySize)
    A = L - R - D
    H = min(A / 2, 31Gi)            heap, initial = max
    P = A - H                       page cache
    T = 30% of H                    pool of all transactions' memory

``deployment/docker-compose/neo4j/memory-entrypoint.sh`` implements the same arithmetic in POSIX sh for the container (the image has no
Python); ``tests/unit/services/graph_db/store_memory/test_wrapper_parity.py`` fails when the two drift apart.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from fractions import Fraction

MIB = 1
MAX_SIZE_MIB = 1024**3  # a size above a pebibyte is a typo
GIB = 1024 * MIB

# What the JVM holds outside the heap, page cache and direct memory (it was one number, 800 MiB, measured on one 32-CPU
# host, where JVM memory outside the heap grew from 410 to 491 to 603 MiB at 4, 32 and 96 CPUs). It is now a sum of stated maxima,
# each held by a JVM flag the wrapper sets, so that it cannot grow with the CPU count or with time:
#   JVM_BASE         120  symbols, shared libraries, the JVM's own tables, NMT-free "other"
#   CODE_CACHE       192  -XX:ReservedCodeCacheSize (the JVM default is 240; the store used about 70 after hours of suites)
#   METASPACE        256  -XX:MaxMetaspaceSize (about 110 in use)
#   GC               5 % of L: G1's remembered sets and card tables are about 10 % of the heap, and the heap is at most 40 % of L
#   THREADS          4 per GC, concurrent GC and JIT compiler thread, each capped by a flag (GC 8, concurrent GC a quarter of
#                    that, compiler 4) so a 128-CPU node costs what an 8-CPU one does
# Then FREE_PERCENT of L stays unused (the anonymous-memory gate is 90 % of L), as before.
JVM_BASE = 120 * MIB
CODE_CACHE = 192 * MIB
METASPACE = 256 * MIB
GC_PERCENT_OF_LIMIT = 5
THREAD_NATIVE = 4 * MIB
GC_THREADS_MAX = 8
COMPILER_THREADS_MAX = 4
FREE_PERCENT = 10
# HEAP FLOOR. The live set of the store (parsed and planned statements, one entry per distinct statement text; no 5.26 setting bounds it)
# may fill at most 75 % of the heap: G1's time stays under the 5 % gate up to there and climbs steeply above (measured at 3977 MiB:
# live/heap 52 % -> 1.1 % GC, 76-78 % -> 2.5-4.0 %). So heap >= live / 0.75, and the transaction pool is memory the store may be using
# at that moment too: heap >= live / 0.75 + pool. The rule has no margin of its own (deployment/neo4j/ci/heap_rule.py, integer arithmetic).
# The live set that matters is what PRODUCT code sends. Each nightly step records the texts product code sent during it, and the nightly
# replays them on a fresh store at the smallest size and judges the MAXIMUM live set of the rounds: for each step and for all of them
# together (deployment/neo4j/ci/lmin-sequence.sh, phase measure). A store that ran the suites holds their own test-only texts as well
# (199 MiB for the production texts against 689 MiB for all of them), which the floor does not have to hold. The text set stays closed only
# while no value is written into statement text (common/query_shape.py, tests/support/query_vocabulary.py).
# TRANSACTION POOL is a POLICY, not a derivation: 30 % of the heap, a per-transaction cap of half of it, so two statements at the cap
# can run side by side and a heavier one is refused (MemoryLimitExceeded) instead of ending the JVM. What the pool buys is checked, not
# derived: the same nightly runs the pool-saturating load on the store that product texts alone have aged and gates 0 organic Full GCs.
DIRECT_PERCENT = 5
DIRECT_MIN = 64 * MIB
DIRECT_MAX = 512 * MIB
HEAP_PERCENT_OF_AVAILABLE = 50
HEAP_CEILING = 31 * GIB  # above this the JVM loses compressed object pointers
HEAP_FLOOR = 1280 * MIB
TX_POOL_PERCENT_OF_HEAP = 30
TX_POOL_MIN = 10 * MIB  # Neo4j 5.26 takes 0 (no limit) or at least 10 MiB for the global transaction pool
PAGE_CACHE_FLOOR = 64 * MIB
TX_CAP_DIVISOR = 2  # one statement may take at most this share of the pool: a heavy one is refused, the store keeps running
DEFAULT_MEMORY_SHARE_PERCENT = 25  # of the host, when the container has no limit and this is not Kubernetes

# A Neo4j size: at most 12 digits, then an optional unit: k, m, g or t in either case (with up to 6 decimals: 1.5g), optionally followed by
# iB or B, or B alone.
# The same pattern as SIZE_PATTERN in deployment/docker-compose/neo4j/memory-entrypoint.sh and the Helm chart's neo4jSizePattern.
SIZE_PATTERN = r"^[0-9]{1,12}((\.[0-9]{1,6})?[kKmMgGtT]([iI]?[bB])?|[bB])?$"
SHARE_PATTERN = r"^(1(\.0+)?|0?\.[0-9]+|0\.?)$"
_SIZE = re.compile(SIZE_PATTERN)
_SHARE = re.compile(SHARE_PATTERN)
_UNIT_BYTES = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}


class BudgetError(ValueError):
    """The store cannot be given a safe memory budget in this container."""


@dataclass(frozen=True)
class ContainerMemory:
    """What the probe found. ``limit_bytes`` is None when the container is unlimited."""

    limit_bytes: int | None
    source: str
    kubernetes: bool = False
    host_bytes: int | None = None
    determined: bool = True  # False: the cgroup cannot be read, so a limit may exist (fail closed)


@dataclass(frozen=True)
class Overrides:
    """Sizes the operator set, in MiB (None = derive)."""

    heap_initial: int | None = None
    heap_max: int | None = None
    page_cache: int | None = None
    direct: int | None = None
    tx_pool: int | None = None
    tx_cap: int | None = None
    # JVM flags the operator set that the wrapper otherwise caps: the reserve is computed from theirs.
    gc_threads: int | None = None
    conc_gc_threads: int | None = None
    compiler_threads: int | None = None
    tiered_compilation: bool = True  # False when the operator set -XX:-TieredCompilation
    code_cache: int | None = None
    metaspace: int | None = None


@dataclass(frozen=True)
class Budget:
    """All sizes in MiB. ``limit`` is the L the budget was derived from."""

    limit: int
    reserve: int
    direct: int
    heap_initial: int
    heap_max: int
    page_cache: int
    tx_pool: int
    tx_cap: int
    warnings: tuple[str, ...] = field(default=())
    cpus: int = 1


def parse_size_mib(text: str, *, allow_zero: bool = False) -> int:
    """A Neo4j size ("2G", "1536m", "1.5g", "512M", plain bytes) in whole MiB, rounded down; BudgetError if unreadable or < 1 MiB.
    With ``allow_zero`` a zero size is 0 (Neo4j's "no limit", for the two transaction-memory settings)."""
    if not _SIZE.fullmatch(text or ""):
        raise BudgetError(f"cannot read the memory size {text!r}: use digits and k, m, g or t, optionally with iB or B (2g, 1536m, 2GiB)")
    digits = text.rstrip("bB").rstrip("iI")
    unit = digits[-1].lower() if digits[-1:].isalpha() else ""
    number = Fraction(digits.rstrip("kKmMgGtT"))
    mib = int(number * _UNIT_BYTES[unit] // (1024**2))
    if mib < 1:
        if allow_zero and number == 0:
            return 0
        raise BudgetError(f"the memory size {text!r} is below 1 MiB")
    if mib > MAX_SIZE_MIB:
        raise BudgetError(f"the memory size {text!r} is above 1 PiB")
    return mib


_JVM_SIZE = re.compile(r"^[0-9]{1,12}[kKmMgG]?$")


def parse_jvm_size_mib(text: str) -> int:
    """A size in the JVM's own syntax (whole numbers, optionally k, m or g: no decimals, no iB) in whole MiB. The wrapper forwards the text
    to the JVM unchanged, and HotSpot refuses ``1.5g``, so it must not be budgeted as if it worked."""
    if not _JVM_SIZE.fullmatch(text or ""):
        raise BudgetError(f"the JVM flag value {text!r} is not a size the JVM reads: use whole numbers with k, m or g (for example 256m)")
    return parse_size_mib(text)


def parse_share_percent(text: str) -> int:
    """NEO4J_MEMORY_SHARE ("0.25") as a whole percent, half up; BudgetError unless it is above 0 and at most 1."""
    # exact, from the decimal digits: float(0.145) * 100 is 14.499999999999998, not a half
    percent = int(Fraction(text) * 100 + Fraction(1, 2)) if _SHARE.fullmatch(text or "") else 0
    if not 1 <= percent <= 100:
        raise BudgetError(f"NEO4J_MEMORY_SHARE must be above 0 and at most 1, got {text!r}")
    return percent


def jvm_threads(cpus: int, overrides: Overrides = Overrides()) -> tuple[int, int, int]:
    """(parallel GC, concurrent GC, JIT compiler) threads on ``cpus`` CPUs: the wrapper's caps, or the operator's own flags."""
    capped = max(1, min(cpus, GC_THREADS_MAX))
    parallel = overrides.gc_threads or capped
    concurrent = overrides.conc_gc_threads or max(1, capped // 4)  # a quarter of the capped count, whatever the operator set for GC
    return parallel, concurrent, overrides.compiler_threads or max(2, min(cpus, COMPILER_THREADS_MAX))


def jvm_flags(cpus: int, overrides: Overrides = Overrides()) -> tuple[str, ...]:
    """The JVM flags that hold the native reserve to its stated maxima, in the order the wrapper adds them (an operator's own
    flag for the same setting is kept instead)."""
    parallel, concurrent, compiler = jvm_threads(cpus, overrides)
    flags = (
        (overrides.code_cache, f"-XX:ReservedCodeCacheSize={CODE_CACHE}m"),
        (overrides.metaspace, f"-XX:MaxMetaspaceSize={METASPACE}m"),
        (overrides.gc_threads, f"-XX:ParallelGCThreads={parallel}"),
        (overrides.conc_gc_threads, f"-XX:ConcGCThreads={concurrent}"),
        (overrides.compiler_threads, f"-XX:CICompilerCount={compiler}"),
    )
    return tuple(flag for operator, flag in flags if operator is None)


def native_memory(limit: int, cpus: int, overrides: Overrides = Overrides()) -> int:
    """MiB the JVM may hold outside heap, page cache and direct memory, on ``cpus`` CPUs in a container of ``limit`` MiB."""
    code = overrides.code_cache if overrides.code_cache is not None else CODE_CACHE
    meta = overrides.metaspace if overrides.metaspace is not None else METASPACE
    return JVM_BASE + code + meta + limit * GC_PERCENT_OF_LIMIT // 100 + THREAD_NATIVE * sum(jvm_threads(cpus, overrides))


def _reserve(limit: int, cpus: int, overrides: Overrides = Overrides()) -> int:
    return native_memory(limit, cpus, overrides) + limit * FREE_PERCENT // 100


def _direct(limit: int) -> int:
    return min(DIRECT_MAX, max(DIRECT_MIN, limit * DIRECT_PERCENT // 100))


def _tx_pool(heap_max: int) -> int:
    return heap_max * TX_POOL_PERCENT_OF_HEAP // 100


def smallest_limit(cpus: int = GC_THREADS_MAX, overrides: Overrides = Overrides()) -> int:
    """The FIRST limit in MiB, on ``cpus`` CPUs, whose derived heap reaches HEAP_FLOOR: not a threshold. Each rounded deduction (GC, free margin, direct
    memory) steps up on its own multiples, so the heap can fall one MiB at a limit above this one and recover at the next (with the default
    flags every 20th MiB, for example 3979 -> 3980), and a pin that raises a deduction can make such a dip land under the floor. A caller that
    needs "every limit from here up works" must check the limit it has (``derive`` does). From GC_THREADS_MAX CPUs up the thread caps hold
    it constant, so the default is the worst case, the one a chart can check without knowing the node."""
    # Start at a lower bound that cannot exceed the answer (each floored term is at least its real value minus 1), not at the floor: a
    # native-memory pin of a terabyte would otherwise walk a billion candidates.
    heap_need = -(-HEAP_FLOOR * 100 // HEAP_PERCENT_OF_AVAILABLE)
    fixed = native_memory(0, cpus, overrides)
    start = (heap_need + fixed + DIRECT_MIN - 2) * 100 // (100 - GC_PERCENT_OF_LIMIT - FREE_PERCENT) - 1
    limit = max(HEAP_FLOOR, start)
    while _derive_default(limit, cpus, overrides)[0] < HEAP_FLOOR:
        limit += 1
    return limit


def _derive_default(limit: int, cpus: int, overrides: Overrides = Overrides()) -> tuple[int, int, int, int]:
    reserve, direct = _reserve(limit, cpus, overrides), _direct(limit)
    available = limit - reserve - direct
    heap = min(available * HEAP_PERCENT_OF_AVAILABLE // 100, HEAP_CEILING)
    return heap, available - heap, reserve, direct


def effective_limit_mib(memory: ContainerMemory, share_percent: int = DEFAULT_MEMORY_SHARE_PERCENT) -> int:
    """L in MiB: the container's limit, or for an unlimited one outside Kubernetes a share of the host."""
    if not memory.determined:
        raise BudgetError(
            f"cannot tell this container's memory limit ({memory.source}): set the heap and page cache sizes yourself"
        )
    if memory.limit_bytes is not None:
        return memory.limit_bytes // (1024**2)
    if memory.kubernetes:
        raise BudgetError(
            "the Neo4j pod has no memory limit: set resources.limits.memory (the store sizes its heap and page cache "
            "from it, and an unbounded pod is killed by the node under pressure)"
        )
    if memory.host_bytes is None:
        raise BudgetError("the container has no memory limit and the host memory is unknown: set a memory limit")
    if not 1 <= share_percent <= 100:
        raise BudgetError(f"NEO4J_MEMORY_SHARE must be between 0 and 1, got {share_percent / 100}")
    return memory.host_bytes // (1024**2) * share_percent // 100


def derive(
    memory: ContainerMemory,
    overrides: Overrides = Overrides(),
    *,
    share_percent: int = DEFAULT_MEMORY_SHARE_PERCENT,
    cpus: int = GC_THREADS_MAX,
) -> Budget:
    """The budget for ``memory``, keeping what the operator set and deriving the rest from what remains."""
    if not memory.determined and overrides.heap_max is not None and overrides.page_cache is not None and memory.host_bytes:
        memory = ContainerMemory(memory.host_bytes, memory.source, memory.kubernetes, memory.host_bytes)  # both sizes given: no limit needed
    limit = effective_limit_mib(memory, share_percent)
    if overrides.compiler_threads == 1 and overrides.tiered_compilation:
        raise BudgetError("-XX:CICompilerCount=1 needs -XX:-TieredCompilation: with tiered compilation (the default) the JVM refuses to start below 2 compiler threads")
    l_min = smallest_limit(cpus, overrides)
    warnings: list[str] = []
    # The smallest limit is about the default split. An operator who pinned the heap, the page cache or direct memory has chosen another: it is
    # checked below (the heap and page-cache floors), and below the minimum that is a warning, not a refusal.
    pinned = overrides.heap_max is not None or overrides.page_cache is not None or overrides.direct is not None
    if limit < l_min and not pinned:
        raise BudgetError(
            f"{limit} MiB is too small for Neo4j: it needs at least {l_min} MiB so that the heap is {HEAP_FLOOR} MiB or more "
            f"after {_reserve(limit, cpus, overrides)} MiB for native memory and {_direct(limit)} MiB for direct memory. Raise the container's "
            "memory limit."
        )
    reserve = _reserve(limit, cpus, overrides)
    direct = overrides.direct if overrides.direct is not None else _direct(limit)
    available = limit - reserve - direct

    if overrides.heap_max is not None and overrides.page_cache is not None:
        heap, cache = overrides.heap_max, overrides.page_cache
    elif overrides.heap_max is not None:
        heap, cache = overrides.heap_max, available - overrides.heap_max
    elif overrides.page_cache is not None:
        heap, cache = min(available - overrides.page_cache, HEAP_CEILING), overrides.page_cache
    else:
        heap = min(available * HEAP_PERCENT_OF_AVAILABLE // 100, HEAP_CEILING)
        cache = available - heap
    if heap < HEAP_FLOOR:
        if overrides.heap_max is None:  # a derived heap below the floor is refused; one the operator pinned is theirs
            raise BudgetError(f"the heap would be {heap} MiB, below the {HEAP_FLOOR} MiB Neo4j needs: lower the page cache or raise the memory limit")
        warnings.append(f"the heap is {heap} MiB, below the {HEAP_FLOOR} MiB this module derives as the smallest that keeps garbage collection cheap; it was set by the operator")
    if cache < PAGE_CACHE_FLOOR:
        if overrides.page_cache is None:  # a derived cache below the floor is refused; one the operator pinned is theirs (Neo4j sets no minimum)
            raise BudgetError(f"the page cache would be {cache} MiB, below {PAGE_CACHE_FLOOR} MiB: lower the heap or raise the memory limit")
        warnings.append(f"the page cache is {cache} MiB, below the {PAGE_CACHE_FLOOR} MiB this module derives as the smallest useful one; it was set by the operator")
    if heap + cache + reserve + direct > limit:
        warnings.append(
            f"heap {heap} + page cache {cache} + native {reserve} + direct {direct} MiB exceed the {limit} MiB limit: "
            "the container can be killed for memory"
        )
    heap_initial = overrides.heap_initial if overrides.heap_initial is not None else heap
    if heap_initial > heap:
        raise BudgetError(f"the initial heap ({heap_initial} MiB) is above the maximum heap ({heap} MiB)")
    # The heap is pre-touched at start (initial = maximum): initial heap + native + direct must fit the limit, or the container is killed as it
    # starts, again and again. That is certain, not a risk.
    native = native_memory(limit, cpus, overrides)
    if heap_initial + native + direct > limit:
        raise BudgetError(
            f"the initial heap {heap_initial} MiB + {native} MiB for the JVM's native memory + {direct} MiB of direct memory is "
            f"{heap_initial + native + direct} MiB, more than the {limit} MiB limit: the container would be killed as it starts. Lower the heap "
            "or raise the memory limit."
        )
    tx_pool = overrides.tx_pool if overrides.tx_pool is not None else _tx_pool(heap)
    if (tx_pool < TX_POOL_MIN) and not (overrides.tx_pool == 0 and tx_pool == 0):
        raise BudgetError(f"the transaction pool is {tx_pool} MiB: Neo4j needs 0 (no limit) or at least {TX_POOL_MIN} MiB")
    tx_cap = overrides.tx_cap if overrides.tx_cap is not None else tx_pool // TX_CAP_DIVISOR
    return Budget(limit, reserve, direct, heap_initial, heap, cache, tx_pool, tx_cap, tuple(warnings), cpus)
