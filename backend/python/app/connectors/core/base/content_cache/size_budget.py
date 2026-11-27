"""Chunk sizing from measured resources: free disk and inodes, memory, and the largest blob a chunk may hold.

Nothing here is a configured cap. ``measure_budget`` reads the file system and the cgroup; ``ChunkCursor`` packs the
held blobs into chunks that fit that budget, one chunk at a time so the budget can be measured again between chunks.
A blob larger than the budget is never an error: its chunk is marked ``below_floor`` and per-file REST decides it.
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol

from app.connectors.core.base.content_cache.types import Budget, HeldBlob

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

MIB: Final = 1024 * 1024
# GitHub's documented per-file push limit: the largest blob that can exist there. An observed platform maximum, not
# a cap of ours: it is the floor only while a chunk holds a blob of unknown size.
PLATFORM_MAX_BLOB: Final = 100 * MIB
# A blob of unknown size past the first is costed at the repo's observed p99 size; until one is observed, this.
BOOTSTRAP_P99: Final = MIB
# Spike 1: 50,000 wants in one POST (about 1.2 MB) were served.
MAX_WANTS: Final = 50_000
# Bytes the pack's index and the object headers add to every held blob.
OBJECT_OVERHEAD: Final = 128
# A chunk's staging repo, three pack files and the manifest.
INODES_PER_CHUNK: Final = 64
DEFAULT_RESERVE_PERCENT: Final = 10


class RssPricer(Protocol):
    """Anonymous memory a chunk's git group is expected to use: ``a + b * objects + c * largest_object``."""

    def expected(self, objects: int, largest: int) -> int: ...


@dataclass(frozen=True, slots=True)
class BootstrapRss:
    """Conservative start values from Spike 1: 50k blob wants peaked at 118 MB, index-pack of a 1.4 GB pack at about
    115 MB anonymous, and a want-mode fetch holds each object it receives once. Replaced by the fitted model."""

    a: float = 32 * MIB
    b: float = 4096.0
    c: float = 1.0

    def expected(self, objects: int, largest: int) -> int:
        return int(self.a + self.b * objects + self.c * largest)


class RssLedger(Protocol):
    """The container-wide ledger of memory committed by every fetching process (flock file, rows of dead pids reaped)."""

    def committed(self) -> int: ...

    def admit(self, expected: int, *, available: int, reserve: int = 0) -> str | None: ...

    def release(self, ticket: str) -> None: ...


def reserve_percent() -> int:
    raw = os.environ.get("PIPESHUB_CONNECTOR_CACHE_RESERVE_PERCENT", "")
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_RESERVE_PERCENT
    return value if 0 <= value < 100 else DEFAULT_RESERVE_PERCENT


def effective_cpus() -> int:
    """CPUs this process may use: the affinity mask, lowered by a cgroup v2 quota."""
    count = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    quota = _cgroup_file("cpu.max")
    if quota:
        parts = quota.split()
        if len(parts) == 2 and parts[0] != "max":
            with contextlib.suppress(ValueError, ZeroDivisionError):
                count = min(count, max(1, -(-int(parts[0]) // int(parts[1]))))
    return max(1, count)


def _cgroup_dir() -> Path:
    try:
        for line in Path("/proc/self/cgroup").read_text("ascii").splitlines():
            if line.startswith("0::"):
                return Path("/sys/fs/cgroup") / line[3:].lstrip("/")
    except OSError:
        pass
    return Path("/sys/fs/cgroup")


def _cgroup_file(name: str) -> str | None:
    for base in (_cgroup_dir(), Path("/sys/fs/cgroup")):
        try:
            return (base / name).read_text("ascii").strip()
        except OSError:
            continue
    return None


def _meminfo(field: str) -> int:
    try:
        for line in Path("/proc/meminfo").read_text("ascii").splitlines():
            if line.startswith(field + ":"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _anonymous_in_use(limit: int) -> int:
    """Anonymous memory already in use: the cgroup's ``anon`` when it has a limit, else what the host reports used."""
    stat = _cgroup_file("memory.stat")
    if stat:
        found = re.search(r"^anon (\d+)$", stat, re.MULTILINE)
        if found:
            return int(found[1])
    return max(0, _meminfo("MemTotal") - _meminfo("MemAvailable") - _meminfo("Cached")) if limit else 0


def memory_limit() -> int:
    """The cgroup's ``memory.max`` when it is a number, else the host's available memory."""
    raw = _cgroup_file("memory.max")
    if raw and raw.isdigit():
        return int(raw)
    return _meminfo("MemAvailable") + _anonymous_in_use(1)


def measure_budget(
    cache_dir: Path,
    *,
    concurrent_fetches: int,
    ledger: RssLedger | None = None,
    used_bytes: int = 0,
    cap_bytes: int | None = None,
    reserve: int | None = None,
) -> Budget:
    """What one of ``concurrent_fetches`` fetches may use right now.

    Disk and inodes: ``statvfs`` free minus the reserve (a percent of the volume, bytes and inodes alike), under the
    operator's cap when there is one (``cap_bytes`` less ``used_bytes`` already cached). Memory: the cgroup limit (or
    the host's available memory) less the anonymous memory in use, the reserve and what the ledger holds committed
    for every process of the container. The page cache the kernel can reclaim is reported separately.
    """
    share = max(1, concurrent_fetches)
    percent = reserve_percent() if reserve is None else reserve
    st = os.statvfs(cache_dir)
    free = st.f_bavail * st.f_frsize
    disk = max(0, free - st.f_blocks * st.f_frsize * percent // 100)
    if cap_bytes is not None:
        disk = min(disk, max(0, cap_bytes - used_bytes))
    inodes = max(0, st.f_favail - st.f_files * percent // 100) if st.f_files else 2**31
    limit = memory_limit()
    anon_used = _anonymous_in_use(limit)
    committed = ledger.committed() if ledger is not None else 0
    anon_free = max(0, limit - anon_used - limit * percent // 100 - committed)
    anon_share = anon_free // share
    cache_headroom = max(0, limit - anon_used - anon_free) // share
    return Budget(disk // share, anon_share, cache_headroom, inodes // share)


@dataclass(frozen=True, slots=True)
class ChunkPlan:
    index: int
    shas: tuple[str, ...]
    est_bytes: int
    # RLIMIT_FSIZE of the fetch, in bytes: the disk budget the chunk was packed under.
    fsize_bytes: int = 0
    # Git cannot hold this chunk's members within the measured budget: per-file REST decides them.
    below_floor: bool = False
    # Members of unknown size (their cost counted at the floor and at p99).
    unknown: int = 0
    # The size known for each member (absent: unknown), for the caller's own decisions.
    known: tuple[tuple[str, int], ...] = ()


class ChunkCursor:
    """Packs ``held`` into chunks one at a time. ``held`` is read lazily (one lookahead), so a ten-million-entry
    listing is never in memory; the caller measures the budget again before each ``next``.

    ``blob_cap`` is the chunk floor: the largest blob a chunk may have to hold, i.e. the repo's largest measured blob
    when every member of the chunk has a measured size, else the platform maximum. At most one member of unknown size
    is assumed to reach the floor, the others cost ``p99``.
    """

    def __init__(
        self,
        held: Iterable[HeldBlob],
        *,
        blob_cap: int,
        p99: int = BOOTSTRAP_P99,
        max_wants: int = MAX_WANTS,
        model: RssPricer | None = None,
    ) -> None:
        self._it: Iterator[HeldBlob] = iter(held)
        self._ahead: HeldBlob | None = None
        self._index = 0
        self.blob_cap = blob_cap
        self.p99 = p99
        self.max_wants = max_wants
        self.model: RssPricer = model or BootstrapRss()

    def _peek(self) -> HeldBlob | None:
        if self._ahead is None:
            self._ahead = next(self._it, None)
        return self._ahead

    def _take(self) -> HeldBlob:
        item = self._peek()
        assert item is not None
        self._ahead = None
        return item

    def exhausted(self) -> bool:
        return self._peek() is None

    def next(self, budget: Budget) -> ChunkPlan | None:
        first = self._peek()
        if first is None:
            return None
        disk = budget.disk_bytes
        floor = self.blob_cap
        # Members that git cannot hold go to REST in chunks of their own: a blob (or the floor) over the disk budget,
        # or memory or inodes too tight for even one fetch.
        starved = budget.inodes < INODES_PER_CHUNK or disk <= 0

        def git_can_hold(blob: HeldBlob) -> bool:
            if starved:
                return False
            if blob.size_est is None:
                return floor + OBJECT_OVERHEAD <= disk and self.model.expected(1, floor) <= budget.mem_anon_bytes
            return (
                blob.size_est + OBJECT_OVERHEAD <= disk and self.model.expected(1, blob.size_est) <= budget.mem_anon_bytes
            )

        rest_mode = not git_can_hold(first)
        shas: dict[str, None] = {}
        known: dict[str, int] = {}
        known_total = 0
        unknown = 0
        largest = 0
        while (blob := self._peek()) is not None:
            if (not git_can_hold(blob)) != rest_mode or len(shas) >= self.max_wants:
                break
            if blob.sha not in shas:
                if not rest_mode:
                    size = blob.size_est
                    new_known = known_total + (size + OBJECT_OVERHEAD if size is not None else 0)
                    new_unknown = unknown + (1 if size is None else 0)
                    new_largest = max(largest, size if size is not None else floor)
                    cost = new_known + (floor if new_unknown else 0) + max(new_unknown - 1, 0) * self.p99
                    objects = len(shas) + 1
                    if shas and (cost > disk or self.model.expected(objects, new_largest) > budget.mem_anon_bytes):
                        break
                    known_total, unknown, largest = new_known, new_unknown, new_largest
                    if size is not None:
                        known[blob.sha] = size
                shas[blob.sha] = None
            self._take()
        index = self._index
        self._index += 1
        est = known_total + (floor if unknown else 0) + max(unknown - 1, 0) * self.p99
        return ChunkPlan(
            index,
            tuple(shas),
            est,
            fsize_bytes=0 if rest_mode else max(disk, MIB + 64 * len(shas)),
            below_floor=rest_mode,
            unknown=unknown,
            known=tuple(known.items()),
        )


def plan_chunks(held: Iterable[HeldBlob], budget: Budget, *, blob_cap: int, **kwargs: object) -> Iterator[ChunkPlan]:
    """Every chunk of ``held`` under one fixed ``budget`` (pure). Order is the caller's: blobs of known size first and
    unknown last packs best; the plan is correct in any order."""
    cursor = ChunkCursor(held, blob_cap=blob_cap, **kwargs)  # type: ignore[arg-type]
    while (plan := cursor.next(budget)) is not None:
        yield plan


def chunk_floor(measured_largest: int | None, *, all_measured: bool) -> int:
    """The floor: the repo's largest measured blob when every member of the chunk is measured, else the platform max."""
    if all_measured and measured_largest:
        return measured_largest
    return PLATFORM_MAX_BLOB


def halve(plan: ChunkPlan) -> tuple[ChunkPlan, ChunkPlan] | None:
    """Two plans over the halves of ``plan`` (``None`` for a single member). The budget is the parent's."""
    if len(plan.shas) < 2:
        return None
    mid = len(plan.shas) // 2
    sizes = dict(plan.known)
    parts = []
    for shas in (plan.shas[:mid], plan.shas[mid:]):
        known = tuple((s, sizes[s]) for s in shas if s in sizes)
        parts.append(
            ChunkPlan(
                plan.index,
                shas,
                sum(v for _, v in known),
                fsize_bytes=plan.fsize_bytes,
                unknown=len(shas) - len(known),
                known=known,
            )
        )
    return parts[0], parts[1]


__all__ = [
    "BOOTSTRAP_P99",
    "INODES_PER_CHUNK",
    "MAX_WANTS",
    "OBJECT_OVERHEAD",
    "PLATFORM_MAX_BLOB",
    "BootstrapRss",
    "ChunkCursor",
    "ChunkPlan",
    "RssLedger",
    "RssPricer",
    "chunk_floor",
    "effective_cpus",
    "halve",
    "measure_budget",
    "plan_chunks",
]
