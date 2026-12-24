"""The container-wide memory ledger for fetches, and the model that prices one.

One file under container-local scratch, read and written under ``flock``. Rows are ``(pid, start_ticks, ticket,
committed_bytes)``. Every process of the container that fetches admits through it: ``available - sum(live committed)
>= expected + reserve``. Rows of dead pids, and of pids whose start time differs (recycled), are dropped on every
update, so a crashed process never holds memory for good.
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from app.connectors.core.base.content_cache.owner import start_ticks_of

try:
    import fcntl
except ImportError:  # Windows: there is no /proc either, so no row is ever live and the ledger holds nobody
    fcntl = None

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path


@dataclass(frozen=True, slots=True)
class LedgerRow:
    pid: int
    start_ticks: int
    ticket: str
    committed: int
    # The process groups of the git commands this fetch started: the only memory that counts as the commitment already taken.
    groups: tuple[int, ...] = ()


def _live(row: LedgerRow) -> bool:
    return row.start_ticks != 0 and start_ticks_of(row.pid) == row.start_ticks


class RssLedger:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _locked(self) -> Iterator[list[LedgerRow]]:
        """The live rows, with the file locked; whatever the caller leaves in the list is written back."""
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            raw = b""
            while chunk := os.read(fd, 65536):
                raw += chunk
            try:
                loaded = [
                    LedgerRow(int(r[0]), int(r[1]), str(r[2]), int(r[3]), tuple(int(g) for g in (r[4] if len(r) > 4 else ())))
                    for r in json.loads(raw or b"[]")
                ]
            except (ValueError, TypeError, IndexError):
                loaded = []  # an unreadable ledger holds nobody: fail open for admission, never wedge it
            rows = [r for r in loaded if _live(r)]
            yield rows
            data = json.dumps([[r.pid, r.start_ticks, r.ticket, r.committed, list(r.groups)] for r in rows]).encode()
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, data)
        finally:
            os.close(fd)  # closing drops the lock

    def rows(self) -> list[LedgerRow]:
        with self._locked() as rows:
            return list(rows)

    def committed(self) -> int:
        """What the live rows have committed and not yet taken: a fetch's commitment is the peak it expects, and the part of it
        its git children already hold shows in the cgroup's anonymous memory, which the budget has read; counting that part
        here as well would count a running fetch twice."""
        return _outstanding(self.rows())

    def reap(self) -> int:
        """Drop the rows of dead or recycled pids now; returns how many were dropped."""
        try:
            total = len(json.loads(self.path.read_bytes() or b"[]"))
        except (OSError, ValueError):
            total = 0
        return max(0, total - len(self.rows()))

    def admit(self, expected: int, *, available: int, reserve: int = 0) -> str | None:
        """Commit ``expected`` bytes for this process and return the ticket, or None when they do not fit now."""
        with self._locked() as rows:
            if available - _outstanding(rows) < expected + reserve:
                return None
            pid = os.getpid()
            ticket = uuid.uuid4().hex
            rows.append(LedgerRow(pid, start_ticks_of(pid) or 0, ticket, max(0, expected)))
            return ticket

    def attach(self, ticket: str, group: int) -> None:
        """Records a process group of the fetch ``ticket`` (a git command it started): its resident memory is what counts as
        the commitment already taken."""
        with self._locked() as rows:
            rows[:] = [replace(r, groups=(*r.groups, group)) if r.ticket == ticket else r for r in rows]

    def release(self, ticket: str) -> None:
        with self._locked() as rows:
            rows[:] = [r for r in rows if r.ticket != ticket]


def _outstanding(rows: Sequence[LedgerRow]) -> int:
    """Committed bytes not yet resident: each fetch's commitment less the anonymous memory of its own git process groups.
    Nothing else counts (not the service's other children, not the process itself): a commitment is only taken up by the
    fetch that made it."""
    return sum(max(0, row.committed - sum(group_rss_anon(g) for g in row.groups)) for row in rows)


@dataclass(frozen=True, slots=True)
class RssModel:
    """``expected = a + b * objects + c * largest_object`` (bytes of anonymous memory of a chunk's git group)."""

    a: float
    b: float
    c: float

    def expected(self, objects: int, largest: int) -> int:
        return int(self.a + self.b * objects + self.c * largest)


_MIN_LARGEST_SPREAD = 1 << 20  # bytes between the smallest and largest "largest object" before its cost is fitted


def fit_rss_model(samples: Sequence[tuple[int, int, int]], fallback: RssModel) -> RssModel:
    """Least squares over ``(objects, largest, rss_anon_sum)`` samples. Fewer than 4 samples, a singular system or a
    negative coefficient keeps the corresponding part of ``fallback``: the model never prices below what it was told.
    Largest objects that differ by less than ``_MIN_LARGEST_SPREAD`` keep the fallback's per-byte cost."""
    if len(samples) < 4:
        return fallback
    # The same small fetch peaks at 0.7 MB or 7.8 MB depending on when it is sampled (measured on a busy host), so a
    # per-byte cost read over largest objects closer than this is that noise; it keeps the fallback's and a, b are fitted.
    sizes = [lg for _, lg, _ in samples]
    per_byte = max(sizes) - min(sizes) >= _MIN_LARGEST_SPREAD
    n = 3 if per_byte else 2
    rows = [[1.0, float(o), float(lg)][:n] for o, lg, _ in samples]
    ys = [float(y) - (0.0 if per_byte else fallback.c * lg) for _, lg, y in samples]
    ata = [[sum(r[i] * r[j] for r in rows) for j in range(n)] for i in range(n)]
    aty = [sum(r[i] * y for r, y in zip(rows, ys, strict=True)) for i in range(n)]
    for i in range(n):  # a ridge so a constant column (all chunks one size) stays solvable
        ata[i][i] += 1e-6 * (ata[i][i] or 1.0)
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(ata[r][col]))
        if abs(ata[piv][col]) < 1e-12:
            return fallback
        ata[col], ata[piv] = ata[piv], ata[col]
        aty[col], aty[piv] = aty[piv], aty[col]
        for r in range(col + 1, n):
            f = ata[r][col] / ata[col][col]
            for c in range(col, n):
                ata[r][c] -= f * ata[col][c]
            aty[r] -= f * aty[col]
    sol = [0.0] * n
    for i in reversed(range(n)):
        sol[i] = (aty[i] - sum(ata[i][j] * sol[j] for j in range(i + 1, n))) / ata[i][i]
    if not per_byte:
        sol.append(fallback.c)
    a, b, c = (s if s >= 0 else f for s, f in zip(sol, (fallback.a, fallback.b, fallback.c), strict=True))
    return RssModel(a, b, c)


def rss_anon_of(pid: int) -> int:
    """``RssAnon`` of one process in bytes (0 when it is gone); sum it over a group for the model's samples."""
    try:
        with open(f"/proc/{pid}/status", encoding="ascii", errors="replace") as handle:
            for line in handle:
                if line.startswith("RssAnon:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _children_of(pid: int) -> list[int]:
    found: list[int] = []
    try:
        for tid in os.listdir(f"/proc/{pid}/task"):
            with open(f"/proc/{pid}/task/{tid}/children", encoding="ascii") as handle:
                found.extend(int(x) for x in handle.read().split())
    except (OSError, ValueError):
        pass
    return found


def group_rss_anon(pid: int) -> int:
    """``RssAnon`` of ``pid`` and of every process below it (git's transport, index-pack and pack-objects helpers
    are children of the command): what one fetch holds of anonymous memory right now."""
    total, seen, todo = 0, set(), [pid]
    while todo:
        current = todo.pop()
        if current in seen:
            continue
        seen.add(current)
        total += rss_anon_of(current)
        todo.extend(_children_of(current))
    return total


class FittedRss:
    """The memory model learned from this host's own fetches: every finished chunk adds ``(objects, largest object,
    peak anonymous memory of the command group)`` and the model is refitted. Until a few samples exist the bootstrap
    stands, and a fit never prices below the bootstrap's part it could not estimate (``fit_rss_model``)."""

    def __init__(self, bootstrap: RssModel, *, keep: int = 256, samples: Sequence[Sequence[int]] | None = None) -> None:
        self._bootstrap = bootstrap
        self._keep = keep
        self._samples: list[tuple[int, int, int]] = []
        for row in samples or ():
            if len(row) == 3 and all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in row):
                self._samples.append((row[0], row[1], row[2]))
        del self._samples[: -self._keep]
        self.model = fit_rss_model(self._samples, bootstrap)

    def observe(self, objects: int, largest: int, peak_anon_bytes: int) -> None:
        if objects <= 0 or peak_anon_bytes <= 0:
            return
        self._samples.append((int(objects), int(largest), int(peak_anon_bytes)))
        del self._samples[: -self._keep]
        self.model = fit_rss_model(self._samples, self._bootstrap)

    def expected(self, objects: int, largest: int) -> int:
        return self.model.expected(objects, largest)

    def to_list(self) -> list[list[int]]:
        return [list(row) for row in self._samples]


def _io_of(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/io", encoding="ascii") as handle:
            counters = dict(line.split(": ") for line in handle.read().splitlines() if ": " in line)
        return int(counters.get("rchar", 0)) + int(counters.get("wchar", 0))
    except (OSError, ValueError):
        return 0


def group_io_bytes(pid: int) -> int:
    """Bytes read and written by ``pid`` and everything below it (``rchar`` plus ``wchar``): a command that is checking
    objects it already received, or resolving them, moves this although it writes no file and prints nothing."""
    total, seen, todo = 0, set(), [pid]
    while todo:
        current = todo.pop()
        if current in seen:
            continue
        seen.add(current)
        total += _io_of(current)
        todo.extend(_children_of(current))
    return total
