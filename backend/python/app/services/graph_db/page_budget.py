"""How many rows a job may read and write in one page, from the memory it may use and what a row measures.

A job that walks a large graph in pages must not pick the page size by hand: one number is too big where memory is small and wastes
round trips where it is large. The page is a budget divided by the measured size of a row, and the budget is the smaller of

- the store's per-transaction memory cap (``IGraphDBProvider.transaction_memory_cap``; 0 when the store reports none, which is the
  default of every shipped Neo4j, ArangoDB and PostgreSQL), and
- a share of the memory this process can still use (its cgroup limit, else the host's available memory), because a page is read
  whole into Python before it is written, and a store that reports no cap still holds the page's writes in a transaction.

With neither (an unreadable platform) the caller's own fallback applies.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

__all__ = [
    "PROBE_ROWS",
    "deep_size",
    "is_timeout",
    "measured_row_bytes",
    "next_chunk_rows",
    "parse_byte_size",
    "process_memory_budget",
    "rows_per_page",
]

_UNITS = {"": 1, "b": 1, "k": 1 << 10, "kb": 1 << 10, "kib": 1 << 10, "m": 1 << 20, "mb": 1 << 20, "mib": 1 << 20,
          "g": 1 << 30, "gb": 1 << 30, "gib": 1 << 30, "t": 1 << 40, "tb": 1 << 40, "tib": 1 << 40}
# A page may hold at most this share of the memory the process can still use. The rest is for everything else the process does
# (other jobs, requests), which this one cannot see; one 64th leaves a long job a bounded footprint on any size of machine.
_PROCESS_SHARE = 64
_CGROUP_LIMITS = ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")


def parse_byte_size(text: object) -> int:
    """``"2.00GiB"``, ``"512m"``, ``1024`` as bytes; 0 for no limit (``0B``) or a value that is not a size."""
    raw = str(text or "").strip().lower().replace(" ", "")
    head = raw.rstrip("abcdefghijklmnopqrstuvwxyz")
    unit = _UNITS.get(raw[len(head):])
    try:
        return int(float(head) * unit) if unit is not None and head else 0
    except ValueError:
        return 0


def deep_size(value: Any) -> int:  # noqa: ANN401
    """Bytes a row of plain data (dicts, lists, strings, numbers) occupies in this process."""
    size = sys.getsizeof(value)
    if isinstance(value, dict):
        size += sum(deep_size(k) + deep_size(v) for k, v in value.items())
    elif isinstance(value, (list, tuple, set)):
        size += sum(deep_size(v) for v in value)
    return size


def measured_row_bytes(rows: list[dict[str, Any]], *, copies: int = 1) -> int:
    """The largest row of a sample as it sits in memory, times the copies a page keeps of it (the row read, and each edge written
    for it); 0 for no sample."""
    if not rows:
        return 0
    return max(deep_size(row) for row in rows) * max(1, copies)


def _cgroup_in_use(limit_file: Path) -> int:
    """What the cgroup holds that cannot be given back: its current usage less the file cache it can drop (0 when the usage is unreadable)."""
    usage_name = {"memory.max": "memory.current", "memory.limit_in_bytes": "memory.usage_in_bytes"}.get(limit_file.name)
    if usage_name is None:
        return 0
    try:
        used = int((limit_file.parent / usage_name).read_text().strip())
    except (OSError, ValueError):
        return 0
    try:
        for line in (limit_file.parent / "memory.stat").read_text().splitlines():
            key, _, value = line.partition(" ")
            if key in ("inactive_file", "total_inactive_file"):
                used -= int(value)
                break
    except (OSError, ValueError):
        pass
    return max(0, used)


def process_memory_budget(*, meminfo: str = "/proc/meminfo", cgroup_limits: tuple[str, ...] = _CGROUP_LIMITS) -> int:
    """A share of the memory this process can still use, in bytes (its cgroup's limit less what the group holds that cannot be dropped); 0 when it cannot be read."""
    available = 0
    exhausted = False
    try:
        for line in Path(meminfo).read_text().splitlines():
            if line.startswith("MemAvailable:"):
                available = int(line.split()[1]) << 10
                break
    except (OSError, ValueError, IndexError):
        available = 0
    for path in cgroup_limits:
        try:
            limit = int(Path(path).read_text().strip())  # "max" (no limit) is not a number
        except (OSError, ValueError):
            continue
        if limit > 0:
            limit = max(0, limit - _cgroup_in_use(Path(path)))
            exhausted = exhausted or limit == 0
            available = min(available, limit) if available else limit
    # A group with nothing left to give is a readable budget of nothing, not an unreadable one: the smallest page, not the caller's default.
    return max(1, available // _PROCESS_SHARE) if exhausted else available // _PROCESS_SHARE


def rows_per_page(budget_bytes: int, row_bytes: int, *, fallback: int) -> int:
    """Rows that fit ``budget_bytes`` when each costs ``row_bytes``; ``fallback`` when there is no budget or nothing was measured."""
    if budget_bytes <= 0 or row_bytes <= 0:
        return fallback
    return max(1, budget_bytes // row_bytes)


# A transaction should use at most this share of the store's timeout, measured from the time per row of the transaction before it:
# the next one may run slower (the store is busier, its pages colder), and a rolled-back transaction costs all of its work.
_TIME_SHARE = 0.25
# The first transaction of a write has nothing to be measured from, so it writes this many rows. It is a probe, not a bound:
# every later chunk is derived from what the probe took, and a timeout halves the chunk whatever the store reported.
PROBE_ROWS = 100
_GROWTH = 4  # a chunk may grow by this factor over the one before, so one fast chunk does not send the next past the timeout


def next_chunk_rows(previous_rows: int, previous_seconds: float, timeout_seconds: float, remaining: int) -> int:
    """Rows the next transaction may write, from the time the one before took and the store's transaction timeout.

    ``timeout_seconds`` 0 (the store does not say) leaves the chunk as the whole remainder: a timeout then shrinks it (``is_timeout``).
    Never below one row, never more than ``_GROWTH`` times the one before, never more than what is left."""
    if remaining <= 0:
        return 0
    if timeout_seconds <= 0:
        return remaining
    per_row = max(previous_seconds, 1e-9) / max(previous_rows, 1)
    return max(1, min(remaining, previous_rows * _GROWTH, int(timeout_seconds * _TIME_SHARE / per_row)))


def is_timeout(error: BaseException) -> bool:
    """Whether a store cancelled a transaction for running too long (the class or the text names a timeout), whatever the store."""
    text = f"{type(error).__name__} {error}".lower()
    return any(word in text for word in ("timedout", "timed out", "timeout"))
