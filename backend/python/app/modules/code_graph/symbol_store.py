"""Mappings that keep their entries in a scratch sqlite file and only a byte-bounded cache in memory.

``SpillDict`` and ``SpillSet`` answer the dict and set calls the resolution ladder makes on a ``SymbolIndex``
(``[]``, ``get``, ``in``, ``items``, ``values``, ``len``, iteration, ``setdefault``), so the ladder is unchanged. While
everything fits the byte budget nothing is read back from disk. Values are pickled; a list or set value is changed
through ``append`` / ``add_to``, never by mutating what ``[]`` returned (that copy is not written back).

A ``ScratchStore`` owns the file: one per build, created in a directory the caller picks (never tmpfs by default,
see ``scratch_dir``), locked with ``flock`` while it lives so a sweep of stale files never removes a live build's.
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import pickle
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, ItemsView, Iterator, KeysView
from typing import Any

__all__ = ["DiskReservation", "scratch_limit", "ScratchDiskUnavailable", "ScratchStore", "SpillDict", "SpillMulti", "SpillSet", "Table", "reserve_disk",
           "scratch_dir", "sweep_stale"]

_MISSING = object()
_TMPFS_MAGIC = 0x01021994
_MOUNTINFO = "/proc/self/mountinfo"


def scratch_dir(explicit: str | None = None) -> str:
    """The directory scratch files go in: the operator's choice, else the service data volume (not ``/tmp``)."""
    path = explicit or os.environ.get("CODE_GRAPH_SCRATCH_DIR") or os.path.join(
        os.environ.get("PIPESHUB_DATA_DIR") or os.path.join(os.path.expanduser("~"), ".pipeshub"), "code-graph-scratch")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def _unescape_mount(path: str) -> str:
    """A mount point as ``realpath`` spells it: mountinfo writes a space, tab, newline or backslash as a three-digit octal escape."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), path)


def is_tmpfs(path: str) -> bool:
    try:
        with open(_MOUNTINFO) as f:
            best = ("", "")
            real = os.path.realpath(path)
            for line in f:
                parts = line.split()
                mount, fstype = _unescape_mount(parts[4]), parts[parts.index("-") + 1]
                if (real == mount or real.startswith(mount.rstrip("/") + "/")) and len(mount) >= len(best[0]):
                    best = (mount, fstype)
            return best[1] in ("tmpfs", "ramfs")
    except OSError:
        return False


class ScratchDiskUnavailable(RuntimeError):
    """The scratch volume cannot hold this build's tables now (or filled up while it ran); the repo stays owed."""


class DiskReservation:
    """Bytes of the scratch volume one live build has claimed, kept in a file beside the scratch files.

    Free space is shared by every build that writes to the directory, in this process or another: each reservation is a
    ``<pid>-<random>.reserve`` file holding its bytes and an ``flock`` its owner holds while it lives, so a build asking
    for room counts what the live ones have claimed and not yet written, and a dead one's claim is not counted.
    """

    def __init__(self, path: str, fd: int, need: int) -> None:
        self.path, self._fd, self.need = path, fd, need
        self.scratch: str | None = None      # the sqlite file this reservation covers; what it already holds is on disk

    def release(self) -> None:
        try:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.path)
        finally:       # an unlink that fails must not leave the lock held: the marker could then never be swept
            with contextlib.suppress(OSError):
                os.close(self._fd)


def _claims(directory: str) -> tuple[int, int]:
    """What the live reservations in ``directory`` still have to write (their claim less what their file already holds), and what
    their files already hold."""
    claimed = held = 0
    for name in os.listdir(directory):
        if not name.endswith(".reserve"):
            continue
        path = os.path.join(directory, name)
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:           # its owner is alive: its claim counts
                # "<bytes>" then, once the store exists, "\n<path>": the path may hold spaces, so it is the rest of the marker, not a word.
                head, _, scratch = os.pread(fd, 8192, 0).decode(errors="ignore").partition("\n")
                need = int(head) if head.isdigit() else 0
                scratch = scratch.strip("\x00")
                try:
                    written = os.path.getsize(scratch) if scratch else 0
                except OSError:       # absent, or removed by its owner between the listing and now: nothing written
                    written = 0
                claimed += max(0, need - written)
                held += written
                continue
            with contextlib.suppress(FileNotFoundError):      # its owner is gone
                os.unlink(path)
        finally:
            os.close(fd)
    return claimed, held


_QUANTITY = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|Pi|Ei|k|K|M|G|T|P|E)?$")
_UNITS = {"": 1, "k": 10**3, "K": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15, "E": 10**18,
          "Ki": 1 << 10, "Mi": 1 << 20, "Gi": 1 << 30, "Ti": 1 << 40, "Pi": 1 << 50, "Ei": 1 << 60}


def scratch_limit(env: str = "CODE_GRAPH_SCRATCH_LIMIT") -> int | None:
    """The size limit of the scratch volume where the platform enforces one (a Kubernetes ``emptyDir`` ``sizeLimit``, which the node
    enforces by evicting the pod, and which ``shutil.disk_usage`` does not show: it reports the node's free space), as a Kubernetes quantity
    in the environment; None when there is none or it does not parse."""
    match = _QUANTITY.match(os.environ.get(env, "").strip())
    return int(float(match.group(1)) * _UNITS[match.group(2) or ""]) if match else None


def reserve_disk(directory: str, need: int, free: Callable[[], int], limit: int | None = None) -> DiskReservation:
    """Claim ``need`` bytes of the volume, or raise ``ScratchDiskUnavailable`` when the live builds' claims leave less.

    ``free`` reads the volume's free bytes. It is called under the admission lock and after the claims are counted: a build that writes
    between the two reads only makes the answer more conservative (its bytes are then missing from free space and, a moment ago, still
    counted as claimed), never less. ``limit`` is the size the platform enforces on the volume where it enforces one: the live builds'
    files already count against it, so what they have written is taken off it as well as what they still claim.
    """
    gate = os.open(os.path.join(directory, ".ledger.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(gate, fcntl.LOCK_EX)           # admissions in this directory go one at a time
        others, written = _claims(directory)
        room = free()
        if limit is not None:
            room = min(room, limit - written)
        if room - others < need:
            raise ScratchDiskUnavailable(
                f"{room} bytes free in {directory}, {others} of them claimed by running builds; this one needs about {need}")
        path = os.path.join(directory, f"{os.getpid()}-{secrets.token_hex(6)}.reserve")
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.write(fd, f"{need}".encode())
        except BaseException:        # no DiskReservation owns the descriptor yet: it and the half-made marker go now
            os.close(fd)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
            raise
        return DiskReservation(path, fd, need)
    finally:
        os.close(gate)


class _CountingConnection(sqlite3.Connection):
    """Counts the round trips to sqlite (an executemany is one), the cost the cache and the batching are meant to cut."""

    calls = 0

    def execute(self, *a, **k):  # noqa: ANN002, ANN003, ANN202
        self.calls += 1
        return super().execute(*a, **k)

    def executemany(self, *a, **k):  # noqa: ANN002, ANN003, ANN202
        self.calls += 1
        return super().executemany(*a, **k)


class ScratchStore:
    """One build's sqlite file. ``close`` removes it; the lock is held until then."""

    def __init__(self, directory: str, cache_bytes: int, allow_tmpfs: bool = False,  # noqa: FBT001, FBT002
                 reservation: DiskReservation | None = None, limit: int | None = None) -> None:
        if not allow_tmpfs and is_tmpfs(directory):
            raise RuntimeError(f"scratch directory {directory} is on tmpfs; the spill would live in memory")
        self.path = os.path.join(directory, f"{os.getpid()}-{secrets.token_hex(6)}.sqlite")
        self._reservation = reservation
        self._limit = limit      # the platform's size limit of the volume: a file past it is evicted with the pod, so the build waits instead
        if reservation is not None:
            reservation.scratch = self.path
            os.pwrite(reservation._fd, f"{reservation.need}\n{self.path}".encode(), 0)
        for _ in range(5):
            self._lock_fd = os.open(self.path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:      # a sweeper holds it this instant (it is about to unlink it): lock a fresh one
                os.close(self._lock_fd)
                time.sleep(0.005)
                continue
            if os.fstat(self._lock_fd).st_nlink:
                break
            os.close(self._lock_fd)      # a sweep unlinked the file between creating and locking it: lock a fresh one
        else:
            raise RuntimeError(f"could not lock a scratch file in {directory}")
        try:
            self.db = sqlite3.connect(self.path, check_same_thread=False, factory=_CountingConnection)   # implicit transactions: writes batch up
            self._pending = 0
            self.statements = 0
            for pragma in ("journal_mode=OFF", "synchronous=OFF", "temp_store=FILE"):
                self.db.execute(f"PRAGMA {pragma}")
        except BaseException:
            # A store that never opened is never closed: its lock descriptor and files go now, or the sweep could not remove them (it skips a
            # file whose lock is held, and this process holds it for as long as it lives).
            with contextlib.suppress(Exception):
                self.db.close()
            for suffix in ("", "-journal", ".lock"):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(self.path + suffix)
            os.close(self._lock_fd)
            raise
        self.lock = threading.RLock()
        self.cache_bytes = max(1, cache_bytes)
        self._tables = 0
        self.frozen = False
        self.units = False          # the partitions are running: tables are read, not written (counted when they are)
        # Count, per unit, the distinct keys each table is asked for (the partition working set); off unless a harness asks.
        self.track_distinct = bool(os.environ.get("CODE_GRAPH_TRACK_DISTINCT"))
        self.epoch = 0
        self.shares = 0.0
        self.tables: list[SpillDict] = []
        self.closed = False

    @property
    def calls(self) -> int:
        return self.db.calls

    def wrote(self, n: int = 1) -> None:
        """Count writes; commit every few thousand (one transaction per write made the scan the slowest phase)."""
        self._pending += n
        if self._pending >= 20_000:
            self.db.commit()
            self._pending = 0
            if self._limit is not None and self._held_on_the_volume() > self._limit:
                raise ScratchDiskUnavailable(f"the scratch files on the volume passed its {self._limit} byte limit")

    def _held_on_the_volume(self) -> int:
        """What this build's file and the live builds' files in the same directory hold together: the platform's limit is the volume's, not a
        file's. A build with no reservation has no neighbours to count."""
        own = os.path.getsize(self.path)
        if self._reservation is None:
            return own
        return max(own, _claims(os.path.dirname(self.path))[1])

    def table(self) -> str:
        with self.lock:
            self._tables += 1
            name = f"t{self._tables}"
            self.db.execute(f"CREATE TABLE {name}(k TEXT PRIMARY KEY, v BLOB) WITHOUT ROWID")
            return name

    def dict(self, share: float = 1.0) -> SpillDict:
        return SpillDict(self, self._register(share))

    def multi(self, share: float = 1.0) -> SpillMulti:
        return SpillMulti(self, self._register(share))

    def set(self, share: float = 1.0) -> SpillSet:
        return SpillSet(self, self._register(share))

    def freeze(self) -> None:
        """The scan is done: writes to a table from here on are counted (``late_sets``), the rows table's should be none."""
        self.frozen = True
        for table in self.tables:
            table.build_bloom()

    def begin_units(self) -> None:
        """The partitions start: from here a write to a table, or a read of one whole, is counted (``unit_writes``, ``bypassed``)."""
        self.units = True

    def end_units(self) -> None:
        self.units = False

    def end_unit(self) -> None:
        """A unit is done: what it asked for is its working set (when measured); the next unit starts empty."""
        for table in self.tables:
            table.end_unit()

    def totals(self) -> dict[str, Any]:
        """Store calls and faults of every table, the writes the rows table took after ``freeze``, and (when tracked) the
        distinct keys the units asked for, in all and for the two tables that grow."""
        out: dict[str, Any] = {"sql_calls": self.calls, "reads": sum(t.reads for t in self.tables), "faults": sum(t.faults for t in self.tables),
                               "fallbacks": sum(t.fallbacks for t in self.tables),
                               "cold_reads": sum(t.cold_reads for t in self.tables),
                               "bloom_skips": sum(t.bloom_skips for t in self.tables),
                               "bypassed": sum(t.bypassed for t in self.tables),
                               "unit_writes": sum(t.unit_writes for t in self.tables),
                               "rows_late_sets": sum(t.late_sets for t in self.tables if t.label == "rows")}
        if self.track_distinct:
            out["distinct"] = sum(t.distinct for t in self.tables)
            out["distinct_by_table"] = {t.label or t.origin: t.distinct for t in self.tables if t.distinct}
        return out

    def report(self) -> list[dict[str, Any]]:
        """Per table: where it was made, cache bytes used against its cap, faults so far (for the build trace)."""
        return [{"t": t._t, "at": t.origin, "used": t._used, "cap": t._cap, "faults": t.faults, "cached": dict.__len__(t)}
                for t in self.tables]

    def _register(self, share: float) -> float:
        """Every table asks for a share of the cache budget; the shares are normalised, so the tables together never hold
        more than ``cache_bytes`` (asking for 0.3 + 0.8 means 27% and 73%, not 110%)."""
        self.shares += share
        self.bump()
        return share

    def cap_of(self, share: float) -> int:
        return max(min(65_536, self.cache_bytes // 8), int(self.cache_bytes * share / max(self.shares, share, 1e-9)))

    def bump(self) -> None:
        """The shares changed: every table works its cap out again (it is read on every insert, so it is kept)."""
        self.epoch += 1

    def rebalance(self) -> None:
        """Give each table the share of the cache its data needs: the bytes it holds on disk times its learned live-to-
        pickled ratio. Done once the tables are filled (after the scan), so the tables that are big (block rows) get
        what they need instead of what a guess made before any data was seen."""
        demand = {}
        for table in self.tables:
            # What the table holds in live bytes: its cache (nothing has been written for what was never evicted) or, once
            # entries went to disk, their pickled size times the table's learned live-to-pickled ratio.
            demand[id(table)] = max(1.0, float(table._used), table.disk_bytes() * max(1.0, table._overhead.ratio))
        total = sum(demand.values())
        for table in self.tables:
            table._share = demand[id(table)] / total
        self.shares = 1.0 if total else self.shares
        self.bump()
        for table in self.tables:
            table.trim()
        self.freeze()

    def ordered(self, pairs) -> Iterator[str]:  # noqa: ANN001
        """Record ids in the order of their sort keys (``(key, record_id)`` pairs, taken once), read back in pages."""
        with self.lock:
            name = self.table()
            self.db.execute(f"DROP TABLE {name}")
            self.db.execute(f"CREATE TABLE {name}(k TEXT, v TEXT)")
            self.db.executemany(f"INSERT INTO {name} VALUES(?,?)", pairs)
            self.db.commit()
            self.db.execute(f"CREATE INDEX {name}_k ON {name}(k, v)")
        last: tuple[str, str] | None = None
        while True:
            with self.lock:
                rows = self.db.execute(
                    f"SELECT k, v FROM {name} WHERE (k, v) > (?, ?) ORDER BY k, v LIMIT 5000", last or ("", "")
                ).fetchall() if last else self.db.execute(
                    f"SELECT k, v FROM {name} ORDER BY k, v LIMIT 5000").fetchall()
            if not rows:
                return
            for _, v in rows:
                yield v
            last = rows[-1]

    def size_bytes(self) -> int:
        return os.path.getsize(self.path) if os.path.exists(self.path) else 0

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            with contextlib.suppress(Exception):
                self.db.close()
            for suffix in ("", "-journal", ".lock"):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(self.path + suffix)
        finally:       # descriptors and the claim are given back even when a file cannot be removed (there is no later cleanup step)
            try:
                with contextlib.suppress(OSError):
                    os.close(self._lock_fd)
            finally:
                if self._reservation is not None:
                    self._reservation.release()


def sweep_stale(directory: str) -> int:
    """Remove scratch files whose lock nobody holds (a killed build's); a live build's file is left alone."""
    removed = 0
    for name in os.listdir(directory):
        if not name.endswith(".sqlite.lock"):
            continue
        lock_path = os.path.join(directory, name)
        try:
            fd = os.open(lock_path, os.O_RDWR)
        except OSError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            continue
        for suffix in ("", ):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(lock_path[: -len(".lock")] + suffix)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(lock_path)
        os.close(fd)
        removed += 1
    return removed


def live_size(obj: Any, _seen: set[int] | None = None) -> int:  # noqa: ANN401
    """Bytes an object keeps alive in the interpreter (strings, containers, dataclass attributes), not its pickle's."""
    seen = _seen if _seen is not None else set()
    if id(obj) in seen:
        return 0
    seen.add(id(obj))
    size = sys.getsizeof(obj)
    if isinstance(obj, dict):
        size += sum(live_size(k, seen) + live_size(v, seen) for k, v in obj.items())
    elif isinstance(obj, (list, tuple, set, frozenset)):
        size += sum(live_size(item, seen) for item in obj)
    elif hasattr(obj, "__dict__"):
        size += live_size(vars(obj), seen)
    return size


class _Overhead:
    """Live bytes per pickled byte of one table's entries, learned from a sample of its own values (EWMA)."""

    def __init__(self) -> None:
        self.ratio = 3.0
        self.live_per_item = 0.0
        self._n = 0

    def wants(self, value: Any) -> bool:  # noqa: ANN401
        """Whether this value is a sample: only sampled values are pickled and measured; the rest are sized by the ratio."""
        self._n += 1
        return self._n % (16 if self._n < 4096 else 256) == 1     # the ratio settles; then sample rarely

    def size(self, value: Any, pickled: int, blob: int = 0) -> int:  # noqa: ANN401
        """Live bytes of ``value``: measured for a sample (``pickled`` given); else, from ``blob`` (the stored bytes of this very value, when
        the read has them) by the learned ratio, so a large value is charged as a large one; else the average."""
        if not pickled and blob:
            return int(blob * self.ratio) + 120
        if pickled:
            live = live_size(value)
            self.ratio = 0.8 * self.ratio + 0.2 * (live / pickled)
            self.live_per_item = 0.8 * self.live_per_item + 0.2 * live if self.live_per_item else live
            return live + 120
        return int(self.live_per_item) + 120   # + the cache's own entry (key, tuple, OrderedDict slot)


def _enc(key: Any) -> str:  # noqa: ANN401
    if isinstance(key, str):
        return key
    if isinstance(key, tuple):
        return "\x00" + "\x1f".join(str(part) for part in key)
    return "\x01" + repr(key)


class _Bloom:
    """The keys a table holds, as a handful of bits each: a key it says is absent is absent, so the cold table is not asked.
    A table's absent keys are half of what the ladder looks up, and each one cost a query."""

    __slots__ = ("_bits", "_mask")

    def __init__(self, keys: int) -> None:
        size = 1 << 16
        while size < keys * 12:
            size <<= 1
        self._mask = size - 1
        self._bits = bytearray(size >> 3)

    def _slots(self, key: str) -> tuple[int, int, int]:
        h = hash(key) & 0xFFFFFFFFFFFFFFFF
        step = ((h * 0x9E3779B97F4A7C15) >> 29 | 1) & 0xFFFFFFFFFFFFFFFF
        m = self._mask
        return h & m, (h + step) & m, (h + 2 * step) & m

    def add(self, key: str) -> None:
        bits = self._bits
        for i in self._slots(key):
            bits[i >> 3] |= 1 << (i & 7)

    def maybe(self, key: str) -> bool:
        # The same three probes as ``_slots``, written out: this runs for every absent key a table is asked for.
        bits = self._bits
        m = self._mask
        h = hash(key) & 0xFFFFFFFFFFFFFFFF
        i = h & m
        if not bits[i >> 3] & (1 << (i & 7)):
            return False
        step = ((h * 0x9E3779B97F4A7C15) >> 29 | 1) & 0xFFFFFFFFFFFFFFFF
        i = (h + step) & m
        if not bits[i >> 3] & (1 << (i & 7)):
            return False
        i = (h + 2 * step) & m
        return bool(bits[i >> 3] & (1 << (i & 7)))


_NO_KEY = object()      # a charge that belongs to no entry of the tier


class Table(dict):
    """The in-memory twin of ``SpillDict``: ``t[key]`` is the value or ``None``, and nothing is cached for an absent key.

    The ladder reads every table (spilled or not) with ``t[key]``, so it is one code path; an in-memory table pays a Python
    call only for a key it does not hold."""

    def __missing__(self, key: Any) -> None:  # noqa: ANN401
        return None


class SpillDict(dict):
    """A mapping whose own storage is the hot tier.

    ``t[k]`` is a C-speed lookup on a hit. On a miss CPython calls ``__missing__``, which reads the cold table (sqlite) once
    and caches the answer: the value, or ``None`` for a key that is absent. So the ladder reads ``t[k]`` and treats ``None``
    as absent; ``get`` and ``in`` still work (they go through the same path) but are a Python call each, counted in
    ``fallbacks``, and a test keeps the ladder modules from using them.

    Soundness of the cached ``None``: every write replaces the key's entry in the hot tier (and appends to the cold one),
    so no write can leave a stale answer. Nothing real is ever ``None`` (``__setitem__`` refuses it). Until the first
    eviction the hot tier holds every entry, so a miss in it is a miss for good and no cold read is made.

    Writes are held back (``_dirty``) and go to the cold table when entries are evicted (oldest first, no work on a hit)
    or the table is read whole. The tier is bounded by the table's share of the cache; ``ScratchStore.end_unit`` clears it
    when a harness asks for the working set of each unit.
    """

    def __init__(self, store: ScratchStore, share: float) -> None:
        super().__init__()
        self._s = store
        self._t = store.table()
        self._share = share
        self._cap_epoch, self._cap_value = -1, 0
        # Values held in the hot tier for the length of one unit (never written, never evicted): see ``pin``.
        self._pinned: dict[Any, Any] = {}
        self.reads = 0           # first touches of a key (``__missing__``): the Python calls the hot tier did not absorb
        self.fallbacks = 0       # ``get`` / ``in`` calls: Python calls the ladder is meant not to make
        self.cold_reads = 0      # keys asked of the cold table, by ``__missing__`` or ``prefetch``
        self.bypassed = 0        # whole-table reads of the cold table while units run (should be none)
        self.unit_writes = 0     # writes while units run (should be none on a table the units only read)
        self.late_sets = 0       # writes after ``ScratchStore.freeze`` (the table was meant to be write-once by then)
        self._seen: set[Any] | None = set() if store.track_distinct else None     # keys first touched in the current unit
        self.distinct = 0        # sum over units of the distinct keys each touched: the partition working set
        self.label = ""
        frame = sys._getframe(2)
        self.origin = f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}"
        store.tables.append(self)
        self._overhead = _Overhead()
        self._used = 0
        self.faults = 0          # keys found in the cold table
        self._spilled = False    # something left the hot tier: a key missing from it may be in the cold table
        self._dirty: dict[Any, None] = {}    # keys whose value is not yet in the cold table
        self._sz: dict[Any, int] = {}        # charged size of the entries written since they were last evicted
        self._bloom: _Bloom | None = None    # built once the scan is done (``ScratchStore.freeze``)
        self.bloom_skips = 0     # cold reads the filter answered
        self.tracked = True      # False for a table the build writes to while units run on purpose (its own bookkeeping)
        self._order: deque[Any] = deque()    # keys in the order they entered the hot tier (a key may be listed more than once)

    def disk_bytes(self) -> int:
        self.flush()
        with self._s.lock:
            return int(self._s.db.execute(f"SELECT coalesce(sum(length(v)), 0) FROM {self._t}").fetchone()[0])

    @property
    def _cap(self) -> int:
        if self._cap_epoch != self._s.epoch:
            self._cap_epoch, self._cap_value = self._s.epoch, self._s.cap_of(self._share)
        return self._cap_value

    # -- hot tier
    def _charge(self, size: int, key: Any = _NO_KEY) -> None:  # noqa: ANN401
        """Count ``size`` bytes into the hot tier; with ``key``, remember what that entry costs, so that it gives exactly that back when it leaves."""
        self._used += size
        if key is not _NO_KEY:
            self._sz[key] = self._sz.get(key, 0) + size
        if self._used > self._cap:
            self._evict()

    def _evict(self) -> None:
        """Drop the oldest entries down to a tenth below the cap, so the writes go out in one batch, not one per entry. Each entry gives back
        the bytes it was charged: an entry that alone is over the target is dropped first (it could never stay), then the oldest ones until
        the tier is under the target."""
        self.flush()        # an entry leaves the hot tier only once it is in the cold one
        pinned = self._pinned
        n = dict.__len__(self) - len(pinned)       # what can leave: a unit's pins stay (and are charged to nothing)
        target = self._cap * 0.9
        if n < 1 or self._used <= target:
            return
        victims = 0

        def leave(key: Any) -> None:  # noqa: ANN401
            nonlocal victims
            dict.__delitem__(self, key)
            self._used -= self._sz.pop(key, 0)
            victims += 1

        for key in [k for k, size in self._sz.items() if size > target and k not in pinned and dict.__contains__(self, k)]:
            leave(key)
        order = self._order
        while victims < n and order and self._used > target:
            key = order.popleft()
            if key in pinned or not dict.__contains__(self, key):
                continue
            leave(key)
        self._used = max(self._used, 0)
        self._spilled = True

    def trim(self) -> None:
        """Run when the cap itself shrinks (``ScratchStore.rebalance``): eviction otherwise happens only on an insert."""
        if self._used > self._cap:
            self._evict()

    def drop(self) -> None:
        """Empty the hot tier (what it held is in the cold table); the unit's pinned values stay."""
        self.flush()
        dict.clear(self)
        self._sz.clear()
        self._order.clear()
        self._used = 0
        self._spilled = True
        for key, value in self._pinned.items():
            dict.__setitem__(self, key, value)

    def end_unit(self) -> None:
        if self._seen is not None:      # measuring: each unit starts empty, so its first touches are its distinct keys
            self.distinct += len(self._seen)
            self._seen = set()
            self.drop()

    # -- cold tier
    def build_bloom(self) -> None:
        self.flush()
        with self._s.lock:
            n = self._s.db.execute(f"SELECT count(*) FROM {self._t}").fetchone()[0]
            bloom = _Bloom(n)
            for (k,) in self._s.db.execute(f"SELECT {self._key_column()} FROM {self._t}"):
                bloom.add(k)
        self._bloom = bloom

    def _key_column(self) -> str:
        return "k"

    def _absent_for_sure(self, enc: str) -> bool:
        if self._bloom is not None and not self._bloom.maybe(enc):
            self.bloom_skips += 1
            return True
        return False

    def _cold_one(self, key: Any) -> Any:  # noqa: ANN401
        if self._absent_for_sure(_enc(key)):
            return None
        self.cold_reads += 1
        with self._s.lock:
            row = self._s.db.execute(f"SELECT v FROM {self._t} WHERE k=?", (_enc(key),)).fetchone()
        if row is None:
            return None
        self.faults += 1
        value = pickle.loads(row[0])[1]
        self._charge(self._overhead.size(value, len(row[0]) if self._overhead.wants(value) else 0, len(row[0])), key)
        return value

    def __missing__(self, key: Any) -> Any:  # noqa: ANN401
        """First touch of ``key``: answer from the cold table once, and keep the answer (``None`` when absent)."""
        self.reads += 1
        if self._seen is not None:
            self._seen.add(key)
        value = self._cold_one(key) if self._spilled else None
        if value is None:
            self._charge(100, key)
        dict.__setitem__(self, key, value)
        self._order.append(key)
        if self._used > self._cap:
            self._evict()        # a value over the cap on its own leaves again (the caller holds it for this read)
        return value

    def pin(self, key: Any, value: Any) -> None:  # noqa: ANN401
        """Answer ``key`` with ``value`` until ``unpin_all``, without writing it to the cold table: a unit's loaded facts."""
        self.flush()         # nothing the pin replaces is waiting to be written, and the cold table has what it replaces
        self._spilled = True
        self._pinned[key] = value
        dict.__setitem__(self, key, value)

    def unpin_all(self) -> None:
        self.unpin(list(self._pinned))

    def unpin(self, keys: Any) -> None:  # noqa: ANN401
        """Drop the pins of ``keys`` (those that are pinned): a file whose facts were read for a unit that had no room for it."""
        for key in keys:
            if key not in self._pinned:
                continue
            del self._pinned[key]
            dict.pop(self, key, None)
            size = self._sz.pop(key, None)      # a write made before the pin charged this key; the entry is gone now
            if size:
                self._used -= size

    # -- mapping
    def get(self, key: Any, default: Any = None) -> Any:  # noqa: ANN401
        """A Python call per lookup; the ladder reads ``t[key]`` instead (``None`` for absent)."""
        self.fallbacks += 1
        value = self[key]
        return default if value is None else value

    def __contains__(self, key: object) -> bool:
        self.fallbacks += 1
        return self[key] is not None

    def flush(self) -> None:
        if not self._dirty:
            return
        rows = [(_enc(k), pickle.dumps((k, v), 5)) for k in self._dirty if (v := dict.get(self, k)) is not None]
        rows.sort(key=lambda row: row[0])        # in key order: the table is a b-tree, and a batch of neighbours is a few pages
        self._dirty.clear()
        with self._s.lock:
            self._s.db.executemany(f"INSERT OR REPLACE INTO {self._t} VALUES(?,?)", rows)
            self._s.wrote(len(rows))

    def __setitem__(self, key: Any, value: Any) -> None:  # noqa: ANN401
        if value is None:
            raise ValueError("a table cannot hold None: it is how an absent key is answered")
        if self._s.frozen:
            self.late_sets += 1
        if self._s.units and self.tracked:
            self.unit_writes += 1
        size = self._overhead.size(value, len(pickle.dumps(value, 5)) if self._overhead.wants(value) else 0)
        if self._bloom is not None:
            self._bloom.add(_enc(key))
        if self._pinned and key in self._pinned:
            # A write to a pinned key is a write: it replaces the pin (which was never in the cold table) and the entry is an
            # ordinary one from here on, written out and evicted like any other.
            del self._pinned[key]
            self._used -= self._sz.pop(key, 0)
        old = self._sz.get(key)
        if old is None:
            old = 0
            self._order.append(key)
        dict.__setitem__(self, key, value)
        self._sz[key] = size
        self._dirty[key] = None      # written out when the entry is evicted (or the table is read whole), not before
        self._used += size - old
        if self._used > self._cap:
            self._evict()

    def __delitem__(self, key: Any) -> None:  # noqa: ANN401
        self._dirty.pop(key, None)
        self._pinned.pop(key, None)
        self._used -= self._sz.pop(key, 0)
        with self._s.lock:
            self._s.db.execute(f"DELETE FROM {self._t} WHERE k=?", (_enc(key),))
        dict.pop(self, key, None)

    def setdefault(self, key: Any, default: Any = None) -> Any:  # noqa: ANN401
        current = self[key]
        if current is None:
            self[key] = default
            return default
        return current

    def pop(self, key: Any, *default: Any) -> Any:  # noqa: ANN401
        current = self[key]
        if current is None:
            if default:
                return default[0]
            raise KeyError(key)
        del self[key]
        return current

    def popitem(self) -> tuple[Any, Any]:
        raise NotImplementedError("a spilled table has no last item")

    def clear(self) -> None:
        for key in list(self):
            del self[key]

    def update(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def copy(self) -> dict:
        return {key: self[key] for key in self}

    def __eq__(self, other: object) -> bool:
        return self is other

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.origin} hot={dict.__len__(self)}>"

    # -- the whole table: read from the cold table (everything is in it once flushed), never from the hot tier
    def _whole(self) -> None:
        if self._s.units:
            self.bypassed += 1
        self.flush()

    def __len__(self) -> int:
        self._whole()
        with self._s.lock:
            return self._s.db.execute(f"SELECT count(*) FROM {self._t}").fetchone()[0]

    def __bool__(self) -> bool:
        return bool(self._dirty) or self._len_disk_nonzero()

    def _len_disk_nonzero(self) -> bool:
        with self._s.lock:
            return self._s.db.execute(f"SELECT 1 FROM {self._t} LIMIT 1").fetchone() is not None

    def __iter__(self) -> Iterator[Any]:
        self._whole()
        with self._s.lock:
            keys = [pickle.loads(v)[0] for (v,) in self._s.db.execute(f"SELECT v FROM {self._t}")]
        return iter(keys)

    def keys(self) -> KeysView:
        return KeysView(self)

    def items(self) -> ItemsView:
        return _BulkItems(self)

    def values(self):  # noqa: ANN201
        for _, value in self._bulk():
            yield value

    def _bulk(self) -> Iterator[tuple[Any, Any]]:
        """Every entry in one pass over the cold table (a query per page, not one per key); a unit's pinned values answer for
        their keys. Nothing is added to the hot tier: a whole pass would only push out what the units are reading."""
        self._whole()
        pinned = self._pinned
        with self._s.lock:
            cursor = self._s.db.execute(f"SELECT v FROM {self._t}")
        while True:
            with self._s.lock:
                page = cursor.fetchmany(2_000)
            if not page:
                return
            for (blob,) in page:
                key, value = pickle.loads(blob)
                yield key, (pinned[key] if pinned and key in pinned else value)

    def prefetch(self, keys) -> None:  # noqa: ANN001
        """Read these keys from the cold table in a few queries instead of one by one when the ladder first asks for them.
        An optimisation only: a key left out costs a ``__missing__`` call, a key put in changes no answer."""
        if not self._spilled:
            return
        want = {_enc(key): key for key in keys if not dict.__contains__(self, key)}
        if self._bloom is not None:
            for enc in [e for e in want if not self._bloom.maybe(e)]:
                absent = want.pop(enc)
                dict.__setitem__(self, absent, None)
                self._order.append(absent)
                self._charge(100, absent)
                self.bloom_skips += 1
        names = list(want)
        for start in range(0, len(names), 500):
            chunk = names[start:start + 500]
            self.cold_reads += len(chunk)
            with self._s.lock:
                rows = self._s.db.execute(
                    f"SELECT k, v FROM {self._t} WHERE k IN ({','.join('?' * len(chunk))})", chunk).fetchall()
            found = set()
            for k, v in rows:
                found.add(k)
                self.faults += 1
                value = pickle.loads(v)[1]
                dict.__setitem__(self, want[k], value)
                self._order.append(want[k])
                self._charge(self._overhead.size(value, 0, len(v)), want[k])
            for k in chunk:
                if k not in found:
                    dict.__setitem__(self, want[k], None)
                    self._order.append(want[k])
                    self._charge(100, want[k])

    def append(self, key: Any, item: Any) -> None:  # noqa: ANN401
        """``d[key]`` is a list; add ``item`` to it (creating it)."""
        current = self[key]
        if current is None:
            current = []
        current.append(item)
        self[key] = current

    def add_to(self, key: Any, item: Any) -> None:  # noqa: ANN401
        """``d[key]`` is a set; add ``item`` to it (creating it)."""
        current = self[key]
        if current is None:
            current = set()
        current.add(item)
        self[key] = current


class SpillMulti(SpillDict):
    """A key -> list mapping stored one row per item, so adding to a long list does not rewrite it.

    ``append`` is a single insert; ``t[k]`` reads the key's rows once and keeps the list in the hot tier. Lists are not
    changed in place through ``[]`` (the copy is not written back): use ``append``.

    ``append(key, item, order)`` stores an order key with the item, and a list read from the table comes back sorted by it (then by
    arrival): a list's items can be met in any order and still read in the order of their keys, with no read of what the items stand for.
    A list held in the hot tier is in arrival order until ``drop()`` empties the tier, so a table whose items are given order keys is
    dropped once its scan is done.
    """

    def __init__(self, store: ScratchStore, share: float) -> None:
        super().__init__(store, share)
        self._pending_rows: list[tuple[str, str, str]] = []
        self._keyed = False       # an item was appended with an order key: the table's lists read in that order
        self._settled = False     # ``settle()`` ran: the hot tier no longer holds lists in arrival order
        with store.lock:
            store.db.execute(f"DROP TABLE {self._t}")
            store.db.execute(f"CREATE TABLE {self._t}(k TEXT, v TEXT, o TEXT)")
            store.db.execute(f"CREATE INDEX {self._t}_k ON {self._t}(k, o, v)")      # covering: a list is read from the index alone

    def flush(self) -> None:
        if not self._pending_rows:
            return
        rows, self._pending_rows = self._pending_rows, []
        with self._s.lock:
            self._s.db.executemany(f"INSERT INTO {self._t} VALUES(?,?,?)", rows)
            self._s.wrote(len(rows))

    def disk_bytes(self) -> int:
        self.flush()
        with self._s.lock:
            return int(self._s.db.execute(f"SELECT coalesce(sum(length(v) + length(k)), 0) FROM {self._t}").fetchone()[0])

    @staticmethod
    def _size(rows: list) -> int:
        return sum(len(v) + 56 for v in rows) + 200

    def _key_column(self) -> str:
        return "DISTINCT k"

    def _cold_one(self, key: Any) -> Any:  # noqa: ANN401
        if self._absent_for_sure(_enc(key)):
            return None
        self.cold_reads += 1
        self.flush()
        with self._s.lock:
            rows = [v for (v,) in self._s.db.execute(f"SELECT v FROM {self._t} WHERE k=? ORDER BY o, rowid", (_enc(key),))]
        if not rows:
            return None
        self.faults += 1
        self._charge(self._size(rows), key)
        return rows

    def prefetch(self, keys, cap: int | None = None) -> set:  # noqa: ANN001
        """Warm the hot tier with the lists of ``keys``. With ``cap``, a key that has more than ``cap`` entries is neither read whole nor
        kept (at most ``cap + 1`` of its rows leave the cold table): it is returned, and the normal lookup reads it when it is asked for.
        A list kept is always the whole list."""
        over: set = set()
        want = {_enc(key): key for key in keys if not dict.__contains__(self, key)}
        if self._bloom is not None:
            for enc in [e for e in want if not self._bloom.maybe(e)]:
                absent = want.pop(enc)
                dict.__setitem__(self, absent, None)
                self._order.append(absent)
                self._charge(100, absent)
                self.bloom_skips += 1
        if not want:
            return over
        self.flush()
        names = list(want)
        for start in range(0, len(names), 500):
            chunk = names[start:start + 500]
            self.cold_reads += len(chunk)
            marks = ",".join("?" * len(chunk))
            with self._s.lock:
                if cap is None:
                    rows = self._s.db.execute(f"SELECT k, v FROM {self._t} WHERE k IN ({marks}) ORDER BY o, rowid", chunk).fetchall()
                else:
                    rows = self._s.db.execute(
                        f"SELECT k, v FROM (SELECT k, v, o, rowid AS r, row_number() OVER (PARTITION BY k ORDER BY o, rowid) AS n "
                        f"FROM {self._t} WHERE k IN ({marks})) WHERE n <= ? ORDER BY o, r", [*chunk, cap + 1]).fetchall()
            grouped: dict[str, list] = {}
            for k, v in rows:
                grouped.setdefault(k, []).append(v)
            for k in chunk:
                if cap is not None and len(grouped.get(k, ())) > cap:
                    over.add(want[k])
                elif k in grouped:
                    self.faults += 1
                    dict.__setitem__(self, want[k], grouped[k])
                    self._order.append(want[k])
                    self._charge(self._size(grouped[k]), want[k])
                else:
                    dict.__setitem__(self, want[k], None)
                    self._order.append(want[k])
                    self._charge(100, want[k])
        return over

    def append(self, key: Any, item: Any, order: str = "") -> None:  # noqa: ANN401
        if self._s.frozen:
            self.late_sets += 1
        if self._s.units:
            self.unit_writes += 1
        enc = key if key.__class__ is str else _enc(key)
        if order:
            self._keyed = True
        self._pending_rows.append((enc, item, order))
        if self._bloom is not None:
            self._bloom.add(enc)
        if len(self._pending_rows) >= 4000:
            self.flush()
        current = dict.get(self, key)
        if current is not None and order and self._settled:
            # A held list is in the table's order, and an item with an order key may belong anywhere in it: it is read again, from the table.
            dict.pop(self, key, None)
            self._used = max(0, self._used - self._sz.pop(key, 0))
        elif current is not None:                # a held list stays current
            current.append(item)
            self._charge(len(item) + 56, key)
        elif not self._spilled:                  # the hot tier holds every key: this is the whole list
            dict.__setitem__(self, key, [item])
            self._order.append(key)
            self._charge(self._size([item]), key)
        else:                                    # the rest of the list is in the cold table: read on demand
            dict.pop(self, key, None)

    def settle(self) -> None:
        """The scan is over: empty the hot tier, whose lists are in arrival order, so that every list is read from the table, in the order
        of its items' order keys. Items appended with an order key after this are read in their place too."""
        self.drop()
        self._settled = True

    def __setitem__(self, key: Any, value: Any) -> None:  # noqa: ANN401
        if self._keyed:
            # The items would get no order key and read before every keyed item of any list appended to later.
            raise TypeError("a list of a table whose items carry order keys is changed by append, not set whole")
        if self._s.units:
            self.unit_writes += 1
        self.flush()
        with self._s.lock:
            self._s.db.execute(f"DELETE FROM {self._t} WHERE k=?", (_enc(key),))
            self._s.db.executemany(f"INSERT INTO {self._t} VALUES(?,?,?)", [(_enc(key), v, "") for v in value])
            self._s.wrote()
        if self._bloom is not None:
            self._bloom.add(_enc(key))
        dict.__setitem__(self, key, list(value) or None)
        self._order.append(key)

    def __delitem__(self, key: Any) -> None:  # noqa: ANN401
        self.flush()
        with self._s.lock:
            self._s.db.execute(f"DELETE FROM {self._t} WHERE k=?", (_enc(key),))
        dict.pop(self, key, None)

    def items(self) -> ItemsView:
        return _Items(self)

    def values(self):  # noqa: ANN201
        for key in list(self):
            yield self[key]

    def __len__(self) -> int:
        self._whole()
        with self._s.lock:
            return self._s.db.execute(f"SELECT count(DISTINCT k) FROM {self._t}").fetchone()[0]

    def __bool__(self) -> bool:
        self.flush()
        return self._len_disk_nonzero()

    def __iter__(self) -> Iterator[str]:
        self._whole()
        with self._s.lock:
            keys = [k for (k,) in self._s.db.execute(f"SELECT DISTINCT k FROM {self._t}")]
        return iter(keys)


class _BulkItems(ItemsView):
    def __iter__(self):  # noqa: ANN204
        yield from self._mapping._bulk()


class _Items(ItemsView):
    def __iter__(self):  # noqa: ANN204
        for key in list(self._mapping):
            yield key, self._mapping[key]


class SpillSet(SpillDict):
    """A set of keys: a table whose value is ``True``. ``t[k]`` is ``True`` or ``None``."""

    def add(self, key: Any) -> None:  # noqa: ANN401
        self[key] = True

    def update(self, keys) -> None:  # noqa: ANN001
        for key in keys:
            self.add(key)

    def difference_update(self, keys) -> None:  # noqa: ANN001
        for key in list(keys):
            self.discard(key)

    def discard(self, key: Any) -> None:  # noqa: ANN401
        if self[key] is not None:
            del self[key]
