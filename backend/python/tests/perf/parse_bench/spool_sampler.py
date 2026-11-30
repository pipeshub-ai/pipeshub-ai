"""Memory of a whole process tree at 100 ms, and the line fitted through size and peak.

Used by the one-large-file mode (``one_file.py``). Stdlib only, reads ``/proc``:

- per process ``Pss``, ``Pss_Anon`` and ``Pss_File`` from ``smaps_rollup``, summed over the root
  and every descendant (shared pages are charged in proportion, so a forked pool is not counted
  once per worker); ``ru_maxrss`` is not used because for a tree it is the largest single process;
- when the run is inside a cgroup scope, ``memory.current``, ``memory.peak`` and ``anon`` / ``file``
  of ``memory.stat``.

``fit_line`` fits ``anon_peak = a + b * size`` by least squares; ``b`` is the figure a spool change
is gated on. Nothing here runs unless the one-file mode is started.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from pathlib import Path
from typing import Any

from tests.perf.parse_bench import proc_cpu

MIB = 1024 * 1024
PSS_FIELDS = ("Pss", "Pss_Anon", "Pss_File")


def parse_rollup(text: str) -> dict[str, int]:
    """``Pss``, ``Pss_Anon`` and ``Pss_File`` of one ``smaps_rollup`` text, in bytes (kB x 1024)."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        if key in PSS_FIELDS:
            try:
                out[key] = int(rest.split()[0]) * 1024
            except (ValueError, IndexError):
                continue
    return out


def parse_stat_counters(text: str, keys: tuple[str, ...] = ("anon", "file")) -> dict[str, int]:
    """Selected ``key value`` counters of a cgroup ``memory.stat`` text."""
    out: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in keys and parts[1].isdigit():
            out[parts[0]] = int(parts[1])
    return out


def tree_pss(root: int, proc: Path = Path("/proc")) -> dict[str, int]:
    """Summed Pss figures of *root* and its descendants; a process that vanished or is unreadable is skipped."""
    try:
        table = proc_cpu.read_table(proc)
    except OSError:
        return {}
    total = dict.fromkeys(PSS_FIELDS, 0)
    total["processes"] = 0
    for pid in proc_cpu.descendants(table, root):
        try:
            got = parse_rollup((proc / str(pid) / "smaps_rollup").read_text())
        except OSError:
            continue
        if not got:
            continue
        total["processes"] += 1
        for key in PSS_FIELDS:
            total[key] += got.get(key, 0)
    return total


def own_cgroup_dir() -> Path | None:
    """The cgroup v2 directory of this process, or None when it cannot be read."""
    try:
        for line in Path("/proc/self/cgroup").read_text().splitlines():
            if line.startswith("0::"):
                return Path("/sys/fs/cgroup") / line[3:].lstrip("/")
    except OSError:
        return None
    return None


def read_cgroup_memory(root: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    for name in ("memory.current", "memory.peak"):
        try:
            text = (root / name).read_text().strip()
        except OSError:
            continue
        if text.isdigit():
            out[name.split(".")[1]] = int(text)
    with contextlib.suppress(OSError):
        out.update(parse_stat_counters((root / "memory.stat").read_text()))
    return out


class MemorySampler(threading.Thread):
    """Samples the tree's Pss (and the cgroup's counters) every *interval* seconds; keeps peaks and a series."""

    def __init__(self, root: int | None = None, cgroup: Path | None = None, interval: float = 0.1,
                 proc: Path = Path("/proc")) -> None:
        super().__init__(name="memory-sampler", daemon=True)
        self.root = os.getpid() if root is None else root
        self.cgroup = cgroup
        self.interval = interval
        self._proc = proc
        self._stop_event = threading.Event()
        self.samples = 0
        self.peak: dict[str, int] = {}
        self.series: list[dict[str, float]] = []
        self.keep_series = True

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        while not self._stop_event.is_set():
            self.sample()
            self._stop_event.wait(self.interval)

    def sample(self) -> dict[str, int]:
        now = {k.lower(): v for k, v in tree_pss(self.root, self._proc).items() if k in PSS_FIELDS}
        if self.cgroup is not None:
            now.update({f"cg_{k}": v for k, v in read_cgroup_memory(self.cgroup).items()})
        self.samples += 1
        for key, value in now.items():
            self.peak[key] = max(self.peak.get(key, 0), value)
        if self.keep_series:
            self.series.append({"t": round(time.monotonic(), 3), **now})
        return now

    def idle(self) -> dict[str, int]:
        """One reading now, not added to the peaks (the footprint before the file is read)."""
        keep = self.peak, self.samples, self.series
        self.peak, self.samples, self.series = {}, 0, []
        try:
            return self.sample()
        finally:
            self.peak, self.samples, self.series = keep

    def summary(self, idle: dict[str, int] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {"samples": self.samples, "interval_s": self.interval,
                               "peak_mib": {k: round(v / MIB, 1) for k, v in sorted(self.peak.items())}}
        if idle is not None:
            out["idle_mib"] = {k: round(v / MIB, 1) for k, v in sorted(idle.items())}
            out["over_idle_mib"] = {k: round((self.peak[k] - idle.get(k, 0)) / MIB, 1) for k in sorted(self.peak)}
        return out


def fit_line(points: list[tuple[float, float]]) -> dict[str, float] | None:
    """Least squares ``y = a + b * x`` through ``(x, y)``; None for fewer than two distinct x.

    Also gives ``r2`` (1.0 for a perfect line) and the number of points.
    """
    n = len(points)
    if n < 2:
        return None
    mean_x = sum(x for x, _ in points) / n
    mean_y = sum(y for _, y in points) / n
    sxx = sum((x - mean_x) ** 2 for x, _ in points)
    if sxx == 0:
        return None
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in points)
    b = sxy / sxx
    a = mean_y - b * mean_x
    ss_tot = sum((y - mean_y) ** 2 for _, y in points)
    ss_res = sum((y - (a + b * x)) ** 2 for x, y in points)
    r2 = 1.0 if ss_tot == 0 else 1.0 - ss_res / ss_tot
    return {"a": a, "b": b, "r2": r2, "n": float(n)}


def median_range(values: list[float]) -> dict[str, float]:
    """Median, min and max of *values* (empty gives an empty dict)."""
    if not values:
        return {}
    ordered = sorted(values)
    mid = len(ordered) // 2
    med = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    return {"median": med, "min": ordered[0], "max": ordered[-1], "n": float(len(ordered))}
