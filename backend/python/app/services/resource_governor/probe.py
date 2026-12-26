"""Cross-platform, no-root resource probing (plan section 5).

Every read here is best-effort: a missing file, permission error, or
malformed value degrades a single field to ``None`` rather than raising.
``SystemResourceProbe.snapshot()`` additionally wraps the whole read in a
blanket try/except so the ResourceGovernor's sample loop can never be
brought down by a probe failure (plan corner case: "Any probe read raises").

Resolution order, cheapest/most-precise first:

- Memory:      cgroup v2 -> cgroup v1 -> /proc/meminfo -> psutil (if
               importable) -> platform sysconf/ctypes total-only.
- CPU quota:   cgroup v2 cpu.max -> cgroup v1 cfs_quota/period ->
               sched_getaffinity -> os.cpu_count().
- CPU usage:   cgroup v2 cpu.stat usage_usec -> cgroup v1 cpuacct.usage ->
               /proc/stat -> os.times() (portable) -> psutil.cpu_times().

CPU *utilisation* is derived from the delta between two cumulative-counter
reads divided by wall-clock elapsed time (plan section 4.3) — never from
``psutil.cpu_percent()`` or ``getloadavg()``, both of which alias short
bursts and under-report exactly the small-record (Jira/Confluence) workload
this system must scale up for.
"""
from __future__ import annotations

import functools
import hashlib
import logging
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from app.services.resource_governor.models import ResourceSnapshot
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

try:
    import psutil  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - environment dependent, no hard dependency
    psutil = None  # type: ignore[assignment]

_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROC_SELF_CGROUP = Path("/proc/self/cgroup")
_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
_PROC_MEMINFO = Path("/proc/meminfo")
_PROC_STAT = Path("/proc/stat")
# Some kernels report this sentinel for memory.limit_in_bytes / memsw limits
# under cgroup v1 to mean "no limit" (2^63 - 4096, platform page aligned).
_MEM_V1_NO_LIMIT_SENTINEL = 1 << 62

# Baseline memory calibration (plan: "Fix 1 — Baseline Memory Reservation").
_BASELINE_MEMORY_ENV_VAR = "GOVERNOR_BASELINE_MEMORY_MB"
_BASELINE_CALIBRATION_SAMPLES = 3
# Most of the cgroup limit the baseline may claim. ``mem_pressure`` nets the
# baseline out of both sides of its ratio, so any value still reads 1.0 on a
# full cgroup; this cap is about keeping the remaining denominator wide
# enough that one document's working set can't swing the reading from idle
# to critical and set the controller oscillating.
_MAX_BASELINE_LIMIT_FRACTION = 0.5


class ResourceProbe(Protocol):
    def snapshot(self) -> ResourceSnapshot: ...

    def peek(self) -> ResourceSnapshot:
        """A reading with no side effects: it commits no CPU counter and counts toward no baseline calibration, so the next
        ``snapshot`` is exactly the one it would have been without the peek. CPU figures are ``None`` (they are deltas)."""
        ...


# ---------------------------------------------------------------------------
# Low-level file helpers — never raise.
# ---------------------------------------------------------------------------


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except (OSError, ValueError):
        return None


def _read_int(path: Path) -> int | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _resolve_cgroup_path(v1_controller: str, v1_filename: str, v2_filename: str | None = None) -> Path | None:
    """Locate a cgroup file under either version, including a host-mounted
    (non-namespaced) cgroupfs — see corner case: "Nested/host-mounted
    cgroupfs".

    Tries, in order: this process's own relative path via ``/proc/self/cgroup``
    joined onto the cgroup root (the host's full cgroupfs, or a cgroup
    namespace rooted above this process), then the v2 file and the v1
    controller file directly under the root (the container's own cgroup mounted
    at ``/sys/fs/cgroup``, where its membership path is not visible).
    """
    v2_name = v2_filename or v1_filename
    direct_v2 = _CGROUP_ROOT / v2_name
    direct_v1 = _CGROUP_ROOT / v1_controller / v1_filename

    # The mount root is the hierarchy root, or, in a cgroup namespace, the
    # namespace's root cgroup: the file directly under it is that cgroup's,
    # not this process's. So this process's own membership
    # (``/proc/self/cgroup``, relative to the same root) is tried first; a
    # direct file answers only when the membership path is not mounted, i.e.
    # only the container's own cgroup is (a private namespace or subtree mount).
    cgroup_self = _read_text(_PROC_SELF_CGROUP)
    for line in (cgroup_self or "").splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        _hier_id, controllers, rel_path = parts
        rel = rel_path.lstrip("/")
        if controllers == "":  # cgroup v2 line: "0::/path"
            candidate = _CGROUP_ROOT / rel / v2_name
            if candidate.exists():
                return candidate
        elif v1_controller in controllers.split(","):
            candidate = _CGROUP_ROOT / v1_controller / rel / v1_filename
            if candidate.exists():
                return candidate
    for direct in (direct_v2, direct_v1):
        if direct.exists():
            return direct
    return None


def _with_ancestors(path: Path | None, stop: Path) -> list[Path]:
    """``path`` then the same-named file of every visible ancestor cgroup, nearest first, up to ``stop``.

    A limit on an ancestor binds every process below it, so the effective limit is the tightest one on
    the way up (``app.capacity.cgroup`` walks the same way, and the tests hold both to the same answer). Only
    directories under the mount are visible: with just the container's own cgroup mounted this is the one
    file. ``stop`` is the hierarchy root (the controller directory under v1).
    """
    if path is None:
        return []
    found = [path]
    directory = path.parent
    while directory != stop and stop in directory.parents:
        directory = directory.parent
        candidate = directory / path.name
        if candidate.exists():
            found.append(candidate)
    return found


def _tightest(levels: list[tuple[float, Path]]) -> tuple[float, Path] | None:
    """The smallest limit and the file that holds it; on a tie the nearest level (the member's own)."""
    best: tuple[float, Path] | None = None
    for limit, file in levels:
        if best is None or limit < best[0]:
            best = (limit, file)
    return best


@functools.cache
def memory_domain_id() -> str | None:
    """An opaque id shared by every process under this memory cgroup, and by no other.

    The cgroup directory's device and inode (unique on a host) with the kernel's boot
    id (unique per host). None where either cannot be read, so callers keep their own
    memory brake.
    """
    boot_id = _read_text(_BOOT_ID)
    limit_file = _resolve_cgroup_path("memory", "memory.limit_in_bytes", "memory.max")
    if not boot_id or limit_file is None:
        return None
    try:
        directory = limit_file.parent.stat()
    except OSError:
        return None
    raw = f"{boot_id.strip()}:{directory.st_dev}:{directory.st_ino}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------


def _memory_stat_value(stat_text: str | None, key: str) -> int:
    """One counter out of ``memory.stat``, or 0 when it cannot be read."""
    if not stat_text:
        return 0
    for line in stat_text.splitlines():
        if line.startswith(key + " "):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return 0
    return 0


def _cgroup_v2_memory() -> tuple[int | None, int | None]:
    """Returns ``(None, None)`` — not a partial result — when no limit is
    set, so the caller falls through the *whole* chain to a source that can
    supply a limit and working set together (corner case: ``memory.max ==
    "max"`` -> treated as no limit, falls through to host total).
    """
    own_max = _resolve_cgroup_path("memory", "memory.max")
    levels: list[tuple[float, Path]] = []
    for file in _with_ancestors(own_max, _CGROUP_ROOT):
        raw = _read_text(file)
        if raw is None or raw == "max":
            continue
        try:
            levels.append((int(raw), file))
        except ValueError:
            continue
    tightest = _tightest(levels)
    if tightest is None:
        return None, None
    limit, max_path = int(tightest[0]), tightest[1]

    # The working set is read where the limit binds: under an ancestor's cap the siblings' memory counts too,
    # and pairing the ancestor's limit with the member's own use would read the brake too far from the cap.
    current_path = _resolve_cgroup_path("memory", "memory.current") if max_path == own_max else max_path.parent / "memory.current"
    current = _read_int(current_path) if current_path else None
    if current is None and max_path != own_max:
        max_path = own_max
        current_path = _resolve_cgroup_path("memory", "memory.current")
        current = _read_int(current_path) if current_path else None

    stat_path = _resolve_cgroup_path("memory", "memory.stat") if max_path == own_max else max_path.parent / "memory.stat"
    # All page cache, not just the inactive half. The k8s "working set"
    # convention subtracts only ``inactive_file`` because it is predicting
    # OOM-kill risk and wants to be conservative. This governor is answering a
    # different question — may another document be admitted — and braking on
    # memory the kernel frees on demand is what pins every pool at its floor
    # on a container whose cache is naturally hot (document blobs in, vectors
    # out). Observed on a 10 GiB container: 7.8 GiB unreclaimable read as
    # 9.4 GiB, tripping MEM_HARD with 2 GiB genuinely free, while
    # ``memory.events`` recorded 1431 successful reclaims and zero OOM kills.
    # ``_proc_meminfo_memory`` below already discounts reclaimable cache via
    # MemAvailable; this makes the cgroup paths agree with it.
    file_cache = _memory_stat_value(
        _read_text(stat_path) if stat_path else None, "file"
    )

    # Anonymous memory the kernel has pushed out to swap is no longer in
    # ``memory.current`` but is still this container's demand: a container
    # that is swapping reads *lower* exactly when it is under the most
    # pressure, and the governor never brakes. Count it as used. Read where the
    # limit binds, like ``memory.current``: under an ancestor's cap the
    # siblings' swap shares that cap too. A page read back from swap can keep
    # its swap slot (swap cache) and so count in both ``memory.current`` and
    # here; the overcount is at most the swap size and errs toward braking.
    swap_path = (
        _resolve_cgroup_path("memory", "memory.swap.current")
        if max_path == own_max
        else max_path.parent / "memory.swap.current"
    )
    swapped = _read_int(swap_path) if swap_path else None

    working_set = (
        None if current is None else max(0, current - file_cache) + (swapped or 0)
    )
    return limit, working_set


def _cgroup_v1_memory() -> tuple[int | None, int | None]:
    """Same "all or nothing" contract as :func:`_cgroup_v2_memory` — see its
    docstring."""
    own_limit = _resolve_cgroup_path("memory", "memory.limit_in_bytes")
    levels: list[tuple[float, Path]] = []
    for file in _with_ancestors(own_limit, _CGROUP_ROOT / "memory"):
        value = _read_int(file)
        if value is not None and value < _MEM_V1_NO_LIMIT_SENTINEL:
            levels.append((value, file))
    tightest = _tightest(levels)
    if tightest is None:
        return None, None
    limit, limit_path = int(tightest[0]), tightest[1]

    # Usage is read where the limit binds, as for v2.
    usage_path = _resolve_cgroup_path("memory", "memory.usage_in_bytes") if limit_path == own_limit else limit_path.parent / "memory.usage_in_bytes"
    usage = _read_int(usage_path) if usage_path else None
    if usage is None and limit_path != own_limit:
        limit_path = own_limit
        usage_path = _resolve_cgroup_path("memory", "memory.usage_in_bytes")
        usage = _read_int(usage_path) if usage_path else None

    stat_path = _resolve_cgroup_path("memory", "memory.stat") if limit_path == own_limit else limit_path.parent / "memory.stat"
    # ``total_cache`` is v1's spelling of all reclaimable page cache — see the
    # v2 path for why the whole of it is discounted, not just its inactive half.
    file_cache = _memory_stat_value(
        _read_text(stat_path) if stat_path else None, "total_cache",
    )

    working_set = None if usage is None else max(0, usage - file_cache)
    return limit, working_set


def _proc_meminfo_memory() -> tuple[int | None, int | None]:
    text = _read_text(_PROC_MEMINFO)
    if not text:
        return None, None
    values: dict[str, int] = {}
    for line in text.splitlines():
        match = re.match(r"(\w+):\s+(\d+)\s*kB", line)
        if match:
            values[match.group(1)] = int(match.group(2)) * 1024
    total = values.get("MemTotal")
    available = values.get("MemAvailable")
    if total is None:
        return None, None
    working_set = None if available is None else max(0, total - available)
    return total, working_set


def _host_available_memory() -> int | None:
    """The machine's ``MemAvailable``. ``/proc/meminfo`` is not namespaced, so
    inside a container this is still the host's figure."""
    text = _read_text(_PROC_MEMINFO)
    if not text:
        return None
    match = re.search(r"^MemAvailable:\s+(\d+)\s*kB", text, re.MULTILINE)
    return int(match.group(1)) * 1024 if match else None


_CGROUP_MEMORY_SOURCES = frozenset({"cgroup_v2", "cgroup_v1"})


def _host_shortfall(mem_limit: int | None, working_set_raw: int | None, mem_source: str) -> int | None:
    """Bytes by which the cgroup's headroom exceeds what the host has available.

    Containers' limits may add up to more than the host's memory (no swap to
    absorb the rest). Then the host runs out while this cgroup still reads
    half empty: its OOM killer never fires and the whole machine stalls.
    Counting the shortfall as used lets the governor brake on the host's
    headroom whenever that is the smaller one.

    ``None`` when the comparison cannot be made: no cgroup reading (another
    source, no limit, no working set) or no readable ``MemAvailable``. Nothing
    is added then, and it is not evidence the host has room again.
    """
    if mem_source not in _CGROUP_MEMORY_SOURCES or mem_limit is None or working_set_raw is None:
        return None
    available = _host_available_memory()
    if available is None:
        return None
    return max(0, (mem_limit - working_set_raw) - available)


def _sysconf_memory_total() -> int | None:
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (ValueError, OSError, AttributeError):
        return None
    if pages < 0 or page_size < 0:
        return None
    return pages * page_size


def _psutil_memory() -> tuple[int | None, int | None]:
    if psutil is None:
        return None, None
    try:
        vm = psutil.virtual_memory()
        return int(vm.total), int(vm.total - vm.available)
    except Exception:
        return None, None


def _windows_memory() -> tuple[int | None, int | None]:
    try:
        import ctypes

        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = _MemoryStatusEx()
        stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
            return None, None
        total = int(stat.ullTotalPhys)
        working_set = total - int(stat.ullAvailPhys)
        return total, working_set
    except Exception:
        return None, None


def _resolve_memory() -> tuple[int | None, int | None, str]:
    if sys.platform.startswith("linux"):
        limit, working_set = _cgroup_v2_memory()
        if limit is not None:
            return limit, working_set, "cgroup_v2"
        limit, working_set = _cgroup_v1_memory()
        if limit is not None:
            return limit, working_set, "cgroup_v1"
        limit, working_set = _proc_meminfo_memory()
        if limit is not None:
            return limit, working_set, "proc_meminfo"
        limit, working_set = _psutil_memory()
        if limit is not None:
            return limit, working_set, "psutil"
        return None, None, "unknown"

    if sys.platform == "darwin":
        limit, working_set = _psutil_memory()
        if limit is not None:
            return limit, working_set, "psutil"
        total = _sysconf_memory_total()
        if total is not None:
            return total, None, "sysconf"
        return None, None, "unknown"

    if sys.platform.startswith("win"):
        limit, working_set = _windows_memory()
        if limit is not None:
            return limit, working_set, "win32"
        limit, working_set = _psutil_memory()
        if limit is not None:
            return limit, working_set, "psutil"
        return None, None, "unknown"

    limit, working_set = _psutil_memory()
    if limit is not None:
        return limit, working_set, "psutil"
    return None, None, "unknown"


# ---------------------------------------------------------------------------
# Baseline memory — estimate what co-located idle services (e.g. Docling's
# model weights sitting in the same cgroup/container) hold, so MEM_SOFT/
# MEM_HARD react to *workload* memory rather than a fixed baseline the
# container carries at all times (plan: "Fix 1 — Baseline Memory
# Reservation"). ``ResourceSnapshot.mem_pressure`` subtracts this figure
# from the cgroup limit as well as from the working set — netting it out of
# only the working set would put the brake thresholds beyond the largest
# reading the probe can ever produce.
# ---------------------------------------------------------------------------


class BaselineMemoryTracker:
    """Derives how much of the cgroup's working set is not attributable to
    this process's own workload, and subtracts it before ``mem_pressure`` is
    computed.

    Without this, a sibling service's idle memory (Docling's VLM model
    weights, ~3GB RSS even between documents) permanently inflates
    ``mem_pressure`` in a shared-container deployment. Since growth requires
    ``pressure < MEM_SOFT`` (minus optional ``GROW_BAND``), a baseline that
    never fluctuates can pin every pool's limit at its floor forever, even
    with idle CPU and genuinely free RAM.

    Resolution order:

    - ``GOVERNOR_BASELINE_MEMORY_MB`` env var, if set, wins outright — an
      operator who knows the deployment's idle footprint gets an exact,
      stable number instead of a heuristic.
    - Otherwise, auto-calibrate: track the lowest working-set reading seen
      so far. The first ``calibration_samples`` readings are used only to
      seed this low-water mark — no subtraction is applied yet, so early
      samples fall back to raw (pre-fix) behaviour rather than risking a
      wrong baseline from a cold/partial read. After that warm-up, the
      low-water mark is applied and keeps ratcheting down (never up) as
      lower idle readings arrive, so it also self-corrects if the initial
      calibration window overlapped with real workload memory.

    Either way the result is capped at ``_MAX_BASELINE_LIMIT_FRACTION`` of
    the cgroup limit when one is known.

    This is a heuristic, not a measurement of any specific process's RSS —
    it cannot know that the co-located memory belongs to "Docling"
    specifically, only that the cgroup's *minimum observed* working set is a
    lower bound on non-workload memory. An explicit env var override remains
    the precise option for operators who want it.
    """

    def __init__(self, calibration_samples: int = _BASELINE_CALIBRATION_SAMPLES) -> None:
        self._explicit_bytes = self._read_explicit_override()
        self._calibration_samples = max(1, calibration_samples)
        self._samples_seen = 0
        self._low_water_mark: int | None = None

    @staticmethod
    def _read_explicit_override() -> int | None:
        raw = os.getenv(_BASELINE_MEMORY_ENV_VAR)
        if not raw:
            return None
        try:
            mb = float(raw)
        except ValueError:
            return None
        if mb < 0:
            return None
        return int(mb * 1024 * 1024)

    def baseline_bytes(self, working_set: int) -> int | None:
        """Update internal state from *working_set* and return the current
        baseline in bytes, or ``None`` while still calibrating (auto mode)
        or if no reading has been seen yet."""
        if self._explicit_bytes is not None:
            return self._explicit_bytes
        self._low_water_mark = (
            working_set if self._low_water_mark is None else min(self._low_water_mark, working_set)
        )
        self._samples_seen += 1
        if self._samples_seen < self._calibration_samples:
            return None
        return self._low_water_mark

    def adjust(
        self, working_set: int | None, limit_bytes: int | None = None
    ) -> tuple[int | None, int | None]:
        """Returns ``(adjusted_working_set, baseline_used)``. Both are
        ``None`` if *working_set* itself is unknown; ``baseline_used`` is
        ``None`` (no adjustment) while still calibrating.

        *limit_bytes*, when known, caps the baseline at
        ``_MAX_BASELINE_LIMIT_FRACTION`` of the cgroup limit.
        """
        if working_set is None:
            return None, None
        baseline = self.baseline_bytes(working_set)
        if baseline is None:
            return working_set, None
        if limit_bytes is not None and limit_bytes > 0:
            baseline = min(baseline, int(limit_bytes * _MAX_BASELINE_LIMIT_FRACTION))
        return max(0, working_set - baseline), baseline


# ---------------------------------------------------------------------------
# CPU quota (how many cores this process may use)
# ---------------------------------------------------------------------------


def _parse_cpu_max(path: Path) -> float | None:
    text = _read_text(path)
    if not text:
        return None
    parts = text.split()
    if len(parts) != 2 or parts[0] == "max":
        return None
    try:
        quota_us, period_us = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if period_us <= 0 or quota_us <= 0:
        return None
    return quota_us / period_us


def _v2_cpu_binding() -> tuple[float, Path] | None:
    """The tightest ``cpu.max`` quota (in CPUs) on the member's cgroup and its visible ancestors, with its file."""
    levels = [(q, f) for f in _with_ancestors(_resolve_cgroup_path("cpu", "cpu.max"), _CGROUP_ROOT) if (q := _parse_cpu_max(f)) is not None]
    return _tightest(levels)


def _cgroup_v2_cpu_quota() -> float | None:
    binding = _v2_cpu_binding()
    return None if binding is None else binding[0]


def _v1_cpu_binding() -> tuple[float, Path] | None:
    """The tightest CFS quota (in CPUs) on the member's cgroup and its visible ancestors, with its quota file."""
    levels: list[tuple[float, Path]] = []
    for file in _with_ancestors(_resolve_cgroup_path("cpu", "cpu.cfs_quota_us"), _CGROUP_ROOT / "cpu"):
        quota, period = _read_int(file), _read_int(file.parent / "cpu.cfs_period_us")
        if quota is not None and period is not None and quota > 0 and period > 0:
            levels.append((quota / period, file))
    return _tightest(levels)


def _cgroup_v1_cpu_quota() -> float | None:
    binding = _v1_cpu_binding()
    return None if binding is None else binding[0]


def _own_affinity_cpus() -> int | None:
    """CPUs this process itself may run on (its live affinity mask), whatever the container has."""
    try:
        return len(os.sched_getaffinity(0))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None


def _affinity_cpu_count() -> int | None:
    """CPUs this container may use. A NUMA-pinned cell reports the count from before its pin (left
    in ``PIPESHUB_CONTAINER_CPUS``): the cpu counters read here are container-wide, and the
    ceilings are split over all the container's cells, so a node-local count would shrink both."""
    try:
        own = len(os.sched_getaffinity(0))  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        return None
    raw = os.environ.get("PIPESHUB_CONTAINER_CPUS", "")
    if raw.isascii() and raw.isdigit() and own < int(raw) <= (os.cpu_count() or own):
        return int(raw)
    return own


@functools.cache
def _resolve_effective_cpus() -> tuple[int, str]:
    quota = _cgroup_v2_cpu_quota()
    source = "cgroup_v2"
    if quota is None:
        quota = _cgroup_v1_cpu_quota()
        source = "cgroup_v1"
    affinity = _affinity_cpu_count()
    if quota is not None:
        # A fractional quota rounds down; a smaller affinity mask still wins.
        count = max(1, int(quota))
        if affinity and affinity < count:
            return affinity, "affinity"
        return count, source
    if affinity:
        return affinity, "affinity"
    return max(1, os.cpu_count() or 1), "os_cpu_count"


def effective_cpu_count() -> int:
    """Whole CPUs this process may use, for sizing workers, threads and pools.

    cgroup v2 ``cpu.max`` -> cgroup v1 CFS quota -> ``sched_getaffinity`` ->
    ``os.cpu_count()``. A fractional quota rounds down, never below 1, and a
    smaller affinity mask wins over the quota. Cached for the process lifetime
    and side-effect free; callers must never use a bare ``os.cpu_count()`` to
    size anything.
    """
    return _resolve_effective_cpus()[0]


def effective_cpu_source() -> str:
    """Where :func:`effective_cpu_count` got its answer (for health output)."""
    return _resolve_effective_cpus()[1]


def _resolve_cpu_quota() -> float:
    """CPUs this container can burn, fractions kept (1.5 stays 1.5).

    The smaller of the cgroup quota and the affinity mask, as in
    ``effective_cpu_count``: with a larger quota than cpuset the quota can never
    be reached, so utilisation divided by it would never exceed the cpuset
    share and the utilisation brake could not fire. Ceilings floor this value
    (``ceiling_cpus``); utilisation divides by it as is.
    """
    quota = _cgroup_v2_cpu_quota()
    if quota is None:
        quota = _cgroup_v1_cpu_quota()
    affinity = _affinity_cpu_count()
    if quota is not None:
        return min(quota, float(affinity)) if affinity else quota
    if affinity:
        return float(affinity)
    count = os.cpu_count()
    return float(count) if count else 1.0


# ---------------------------------------------------------------------------
# CPU usage counters (cumulative, for delta-based utilisation — section 4.3)
# ---------------------------------------------------------------------------


def _clock_ticks_per_second() -> float:
    try:
        return float(os.sysconf("SC_CLK_TCK"))
    except (ValueError, OSError, AttributeError):
        return 100.0  # USER_HZ is 100 on virtually every Linux distro


def _cgroup_v2_cpu_stat_field(field: str) -> int | None:
    path = _resolve_cgroup_path("cpu", "cpu.stat")
    text = _read_text(path) if path else None
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith(field + " "):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def _cgroup_v1_cpu_usage_usec() -> int | None:
    path = _resolve_cgroup_path("cpuacct", "cpuacct.usage")
    nanos = _read_int(path) if path else None
    return None if nanos is None else nanos // 1000


def _proc_stat_cpu_usec() -> int | None:
    text = _read_text(_PROC_STAT)
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith("cpu "):
            fields = line.split()[1:]
            try:
                jiffies = sum(int(f) for f in fields[:8])
            except ValueError:
                return None
            hz = _clock_ticks_per_second()
            return int(jiffies * 1_000_000 / hz)
    return None


def _os_times_cpu_usec() -> int | None:
    """Portable fallback: this process's own (+ children's) CPU time.

    Not host-wide, but combined with ``cpu_quota`` this still yields a
    meaningful utilisation figure where no cgroup/proc exists (macOS,
    Windows) — see plan section 4.3.
    """
    try:
        times = os.times()
    except OSError:
        return None
    total = times.user + times.system + times.children_user + times.children_system
    return int(total * 1_000_000)


def _psutil_cpu_usec() -> int | None:
    if psutil is None:
        return None
    try:
        times = psutil.cpu_times()
        return int((times.user + times.system) * 1_000_000)
    except Exception:
        return None


# Sources whose counter sums CPU time across every CPU on the host, not just
# what this container/process is entitled to (/proc/stat's "cpu " line and
# psutil.cpu_times() are both host-wide aggregates). A delta from one of
# these must be normalised by the host's CPU count, never by cpu_quota — a
# small container on a big host would otherwise see a wildly inflated
# "utilisation" and trip the CPU brake despite being idle itself.
_HOST_WIDE_CPU_SOURCES = frozenset({"proc_stat", "psutil"})


def _host_cpu_count() -> int | None:
    count = os.cpu_count()
    return count if count else None


def _resolve_cpu_usage_usec() -> tuple[int | None, str]:
    if sys.platform.startswith("linux"):
        usage = _cgroup_v2_cpu_stat_field("usage_usec")
        if usage is not None:
            return usage, "cgroup_v2"
        usage = _cgroup_v1_cpu_usage_usec()
        if usage is not None:
            return usage, "cgroup_v1"
        usage = _proc_stat_cpu_usec()
        if usage is not None:
            return usage, "proc_stat"
    usage = _os_times_cpu_usec()
    if usage is not None:
        return usage, "os_times"
    usage = _psutil_cpu_usec()
    if usage is not None:
        return usage, "psutil"
    return None, "unknown"


@dataclass(frozen=True)
class _AncestorCpu:
    """The cumulative CPU counters of an ancestor cgroup whose quota is tighter than the member's own."""

    scope: str  # the ancestor's directory: counters of two scopes are not comparable
    quota: float  # CPUs
    usage_usec: int
    throttled_usec: int | None


def _ancestor_cpu() -> _AncestorCpu | None:
    """The counters of the ancestor that binds the CPU quota, or ``None`` when the member's own level binds (or
    nothing is limited, or the ancestor's counter cannot be read).

    The ancestor's counter includes its other children, so it divides by the ancestor's quota, never by the member's
    affinity; the member's own counter keeps dividing by what the member may use. The utilisation is the larger of the
    two, so neither a busy sibling nor a member saturating its own CPUs goes unseen.
    """
    if not sys.platform.startswith("linux"):
        return None
    v2 = _v2_cpu_binding()
    if v2 is not None and v2[1] != _resolve_cgroup_path("cpu", "cpu.max"):
        text = _read_text(v2[1].parent / "cpu.stat")
        fields = dict(line.split()[:2] for line in (text or "").splitlines() if len(line.split()) >= 2)
        try:
            usage = int(fields["usage_usec"])
        except (KeyError, ValueError):
            return None
        try:
            throttled: int | None = int(fields["throttled_usec"])
        except (KeyError, ValueError):
            throttled = None
        return _AncestorCpu(str(v2[1].parent), v2[0], usage, throttled)
    v1 = _v1_cpu_binding()
    if v1 is not None and v1[1] != _resolve_cgroup_path("cpu", "cpu.cfs_quota_us"):
        nanos = _read_int(v1[1].parent / "cpuacct.usage")
        if nanos is not None:
            return _AncestorCpu(str(v1[1].parent), v1[0], nanos // 1000, None)
    return None


def _cgroup_v2_cpu_throttled_usec() -> int | None:
    if not sys.platform.startswith("linux"):
        return None
    return _cgroup_v2_cpu_stat_field("throttled_usec")


# ---------------------------------------------------------------------------
# PSI (pressure stall information) — kernel-side moving average, used as-is.
# ---------------------------------------------------------------------------


def _read_psi_avg10(path: Path | None) -> float | None:
    if path is None:
        return None
    text = _read_text(path)
    if not text:
        return None
    for line in text.splitlines():
        if line.startswith("some "):
            match = re.search(r"avg10=([\d.]+)", line)
            if match:
                try:
                    return float(match.group(1)) / 100.0
                except ValueError:
                    return None
    return None


def _cpu_pressure() -> float | None:
    if not sys.platform.startswith("linux"):
        return None
    return _read_psi_avg10(_resolve_cgroup_path("cpu", "cpu.pressure"))


# Saturation, as the load signal reports it: the container is out of CPU when
# stalls are frequent or the quota is nearly used, out of memory when the
# working set is nearly the limit. Reported only; no limit reads them.
CPU_SATURATED_PSI_AVG60 = 0.20
CPU_SATURATED_UTILISATION = 0.90
MEM_SATURATED_RATIO = 0.90


@dataclass(frozen=True)
class PressureSample:
    """Kernel pressure readings of one tick, for observability only (no limit reads them).

    Every field is ``None`` where the kernel does not expose it (macOS, cgroup v1, PSI disabled):
    unknown is never zero.
    """

    cpu_psi_some_avg10: float | None = None
    cpu_psi_some_avg60: float | None = None
    cpu_psi_full_avg10: float | None = None
    cpu_psi_full_avg60: float | None = None
    mem_psi_some_avg10: float | None = None
    mem_psi_some_avg60: float | None = None
    mem_psi_full_avg10: float | None = None
    mem_psi_full_avg60: float | None = None
    oom_kills_total: int | None = None
    """``oom_kill`` of the cgroup's ``memory.events``; every process of the container shares it."""
    cpu_saturated: bool | None = None
    mem_saturated: bool | None = None
    """This tick's flags (cpu: PSI some avg60 at least 0.20 or utilisation at least 0.90; memory: the
    working set at least 0.90 of the limit); ``None`` when none of the inputs is known."""


def _read_psi(path: Path | None) -> dict[tuple[str, str], float]:
    """``{("some" | "full", "avg10" | "avg60"): ratio}`` from a PSI file, with whatever parsed.

    A missing file, a kernel without PSI, or garbage gives an empty dict (or fewer keys), never an error.
    """
    if path is None:
        return {}
    text = _read_text(path)
    if not text:
        return {}
    out: dict[tuple[str, str], float] = {}
    for line in text.splitlines():
        kind, _, rest = line.partition(" ")
        if kind not in ("some", "full"):
            continue
        for window in ("avg10", "avg60"):
            # A whole number token (the kernel writes "12.34"), and a percentage: anything else, or a
            # ratio outside 0..1, is not a reading and is left out (unknown, never invented).
            match = re.search(rf"(?:^|\s){window}=(\d+(?:\.\d+)?)(?=\s|$)", rest)
            if match:
                ratio = float(match.group(1)) / 100.0
                if 0.0 <= ratio <= 1.0:
                    out[(kind, window)] = ratio
    return out


def _cgroup_oom_kills() -> int | None:
    """Cumulative ``oom_kill`` of this container's memory cgroup, or ``None`` where it is not exposed."""
    if not sys.platform.startswith("linux"):
        return None
    path = _resolve_cgroup_path("memory", "memory.oom_control", "memory.events")
    text = _read_text(path) if path else None
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "oom_kill":
            try:
                return int(parts[1])
            except ValueError:
                return None
    return None


def _saturation_flags(
    cpu_utilisation: float | None, cpu_psi_some_avg60: float | None, mem_ratio: float | None
) -> tuple[bool | None, bool | None]:
    # NaN is no reading: it must not make the flag "known".
    cpu_utilisation = None if cpu_utilisation is not None and cpu_utilisation != cpu_utilisation else cpu_utilisation
    mem_ratio = None if mem_ratio is not None and mem_ratio != mem_ratio else mem_ratio
    cpu_inputs = [v for v in (cpu_utilisation, cpu_psi_some_avg60) if v is not None]
    cpu = (
        None
        if not cpu_inputs
        else bool(
            (cpu_utilisation is not None and cpu_utilisation >= CPU_SATURATED_UTILISATION)
            or (cpu_psi_some_avg60 is not None and cpu_psi_some_avg60 >= CPU_SATURATED_PSI_AVG60)
        )
    )
    mem = None if mem_ratio is None else mem_ratio >= MEM_SATURATED_RATIO
    return cpu, mem


def read_pressure(cpu_utilisation: float | None, mem_ratio: float | None) -> PressureSample:
    """PSI (cpu and memory, some and full, avg10 and avg60), ``oom_kill`` and this tick's saturation flags."""
    if sys.platform.startswith("linux"):
        cpu = _read_psi(_resolve_cgroup_path("cpu", "cpu.pressure"))
        mem = _read_psi(_resolve_cgroup_path("memory", "memory.pressure"))
    else:
        cpu, mem = {}, {}
    cpu_saturated, mem_saturated = _saturation_flags(cpu_utilisation, cpu.get(("some", "avg60")), mem_ratio)
    return PressureSample(
        cpu_psi_some_avg10=cpu.get(("some", "avg10")),
        cpu_psi_some_avg60=cpu.get(("some", "avg60")),
        cpu_psi_full_avg10=cpu.get(("full", "avg10")),
        cpu_psi_full_avg60=cpu.get(("full", "avg60")),
        mem_psi_some_avg10=mem.get(("some", "avg10")),
        mem_psi_some_avg60=mem.get(("some", "avg60")),
        mem_psi_full_avg10=mem.get(("full", "avg10")),
        mem_psi_full_avg60=mem.get(("full", "avg60")),
        oom_kills_total=_cgroup_oom_kills(),
        cpu_saturated=cpu_saturated,
        mem_saturated=mem_saturated,
    )


# ---------------------------------------------------------------------------
# Probe implementation
# ---------------------------------------------------------------------------


class SystemResourceProbe:
    """Stateful cross-platform :class:`ResourceProbe`.

    Stateful only to compute the CPU-utilisation delta between consecutive
    snapshots (plan section 4.3); every individual read remains best-effort
    and the whole method is wrapped so a probe failure degrades to an
    all-``None`` snapshot rather than propagating (corner case: "Any probe
    read raises").
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        baseline_tracker: "BaselineMemoryTracker | None" = None,
    ) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._prev_cpu_usec: int | None = None
        self._prev_cpu_source: str | None = None
        self._prev_ancestor: _AncestorCpu | None = None
        self._prev_throttled_usec: int | None = None
        self._prev_time: float | None = None
        self._baseline_tracker = baseline_tracker or BaselineMemoryTracker()
        self._host_short = False

    def snapshot(self) -> ResourceSnapshot:
        try:
            return self._snapshot_unguarded()
        except Exception:
            logger.exception("ResourceProbe snapshot failed; falling back to a default snapshot")
            return ResourceSnapshot(
                cpu_quota=1.0,
                cpu_utilisation=None,
                cpu_throttled_ratio=None,
                cpu_pressure=None,
                mem_limit_bytes=None,
                mem_working_set_bytes=None,
                source="error",
            )

    def peek(self) -> ResourceSnapshot:
        """Memory as ``snapshot`` reads it, raw, with nothing committed (see ``ResourceProbe.peek``)."""
        try:
            cpu_quota = _resolve_cpu_quota()
            mem_limit, mem_working_set_raw, mem_source = _resolve_memory()
            # The host's shortfall as ``snapshot`` counts it, so a look before the first sample brakes on a short host too. Its
            # transition is not logged here: that is state, and a peek commits none.
            host_short = _host_shortfall(mem_limit, mem_working_set_raw, mem_source)
            if host_short and mem_working_set_raw is not None:
                mem_working_set_raw += host_short
            return ResourceSnapshot(
                cpu_quota=cpu_quota, cpu_utilisation=None, cpu_throttled_ratio=None, cpu_pressure=None,
                mem_limit_bytes=mem_limit, mem_working_set_bytes=mem_working_set_raw,
                mem_working_set_raw_bytes=mem_working_set_raw, mem_host_short_bytes=host_short or 0, mem_baseline_bytes=None,
                source=f"mem={mem_source},peek",
            )
        except Exception as exc:
            from app.utils.error_class import (
                log_failure,  # imported here: the lane child processes import this module and must print nothing
            )

            log_failure(logger, "probe.peek_failed", exc, include_error_text=False, note="falling back to a default snapshot")
            return ResourceSnapshot(
                cpu_quota=1.0, cpu_utilisation=None, cpu_throttled_ratio=None, cpu_pressure=None,
                mem_limit_bytes=None, mem_working_set_bytes=None, source="error",
            )

    def _snapshot_unguarded(self) -> ResourceSnapshot:
        with self._lock:
            now = self._clock()
            cpu_quota = _resolve_cpu_quota()
            mem_limit, mem_working_set_raw, mem_source = _resolve_memory()
            mem_working_set, mem_baseline = (
                self._baseline_tracker.adjust(mem_working_set_raw, mem_limit)
            )
            # After the baseline: the baseline estimates this container's idle footprint, and a
            # busy host at start-up must not be calibrated into it.
            host_short = _host_shortfall(mem_limit, mem_working_set_raw, mem_source)
            if host_short and mem_working_set_raw is not None:
                mem_working_set_raw += host_short
                if mem_working_set is not None:
                    mem_working_set += host_short
            self._note_host_short(host_short, mem_limit)
            cpu_usage_usec, cpu_source = _resolve_cpu_usage_usec()
            throttled_usec = _cgroup_v2_cpu_throttled_usec()
            ancestor = _ancestor_cpu() if cpu_source in ("cgroup_v2", "cgroup_v1") else None

            cpu_utilisation: float | None = None
            cpu_throttled_ratio: float | None = None
            if (
                cpu_usage_usec is not None
                and self._prev_cpu_usec is not None
                and self._prev_time is not None
                and cpu_source == self._prev_cpu_source
            ):
                # A counter delta is only meaningful within the same source:
                # a fallback switch (e.g. cgroup read failure -> os.times())
                # changes scope, so treat it like a first sample instead of
                # diffing two incompatible counters.
                elapsed = now - self._prev_time
                if elapsed > 0:
                    delta_usec = cpu_usage_usec - self._prev_cpu_usec
                    if cpu_source in _HOST_WIDE_CPU_SOURCES:
                        # Host-wide counter: normalise by the host's CPU
                        # count, not this container's quota. Left as None
                        # (no false brake) if that count isn't available.
                        host_cpus = _host_cpu_count()
                        if host_cpus:
                            cpu_utilisation = max(
                                0.0, delta_usec / (elapsed * 1_000_000 * host_cpus)
                            )
                    elif cpu_quota > 0:
                        # A cgroup counter covers the whole container, so it divides by the container's
                        # CPUs. ``os.times`` covers this process (and its children) only, so it divides
                        # by what this process may run on: a cell pinned to one node of a larger
                        # container would otherwise read half busy when it used every CPU it has.
                        scope_cpus = cpu_quota
                        if cpu_source == "os_times":
                            own = _own_affinity_cpus()
                            if own:
                                scope_cpus = min(cpu_quota, float(own))
                        cpu_utilisation = max(0.0, delta_usec / (elapsed * 1_000_000 * scope_cpus))
                    if throttled_usec is not None and self._prev_throttled_usec is not None:
                        throttled_delta = throttled_usec - self._prev_throttled_usec
                        cpu_throttled_ratio = max(0.0, throttled_delta / (elapsed * 1_000_000))

            prev_anc = self._prev_ancestor
            if ancestor is not None and prev_anc is not None and prev_anc.scope == ancestor.scope and self._prev_time is not None:
                # The cap is an ancestor's: its counter (siblings included) over its quota. A change of binding level
                # between samples has another scope and gives no delta, as a change of source does.
                elapsed = now - self._prev_time
                if elapsed > 0 and ancestor.quota > 0:
                    anc_util = max(0.0, (ancestor.usage_usec - prev_anc.usage_usec) / (elapsed * 1_000_000 * ancestor.quota))
                    cpu_utilisation = anc_util if cpu_utilisation is None else max(cpu_utilisation, anc_util)
                    if ancestor.throttled_usec is not None and prev_anc.throttled_usec is not None:
                        anc_throttled = max(0.0, (ancestor.throttled_usec - prev_anc.throttled_usec) / (elapsed * 1_000_000))
                        cpu_throttled_ratio = anc_throttled if cpu_throttled_ratio is None else max(cpu_throttled_ratio, anc_throttled)

            self._prev_cpu_usec = cpu_usage_usec
            self._prev_cpu_source = cpu_source
            self._prev_ancestor = ancestor
            self._prev_throttled_usec = throttled_usec
            self._prev_time = now

            return ResourceSnapshot(
                cpu_quota=cpu_quota,
                cpu_utilisation=cpu_utilisation,
                cpu_throttled_ratio=cpu_throttled_ratio,
                cpu_pressure=_cpu_pressure(),
                mem_limit_bytes=mem_limit,
                mem_working_set_bytes=mem_working_set,
                mem_working_set_raw_bytes=mem_working_set_raw,
                mem_host_short_bytes=host_short or 0,
                mem_baseline_bytes=mem_baseline,
                source=f"mem={mem_source},cpu={cpu_source}",
            )

    def _note_host_short(self, host_short: int | None, mem_limit: int | None) -> None:
        """One line when the host starts to bind tighter than the cgroup, and one when it stops. An unreadable host
        reading (``None``) is neither: the state stays as it was until a reading says which."""
        if host_short is None:
            return
        short = host_short > 0
        if short == self._host_short:
            return
        self._host_short = short
        if short:
            log_event(
                logger, "resource_governor.host_memory_short", level=logging.WARNING,
                short_bytes=host_short, cgroup_limit_bytes=mem_limit,
            )
        else:
            log_event(logger, "resource_governor.host_memory_short_cleared")


def build_probe() -> ResourceProbe:
    return SystemResourceProbe()
