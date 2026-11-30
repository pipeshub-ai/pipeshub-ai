"""Mappings that keep their entries in a scratch sqlite file and only a byte-bounded cache in memory (G-43).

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
import secrets
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import ItemsView, Iterator, MutableMapping, MutableSet
from typing import Any

__all__ = ["DiskReservation", "ScratchDiskUnavailable", "ScratchStore", "SpillDict", "SpillMulti", "SpillSet", "reserve_disk",
           "scratch_dir", "sweep_stale"]

_MISSING = object()
_TMPFS_MAGIC = 0x01021994


def scratch_dir(explicit: str | None = None) -> str:
    """The directory scratch files go in: the operator's choice, else the service data volume (not ``/tmp``)."""
    path = explicit or os.environ.get("CODE_GRAPH_SCRATCH_DIR") or os.path.join(
        os.environ.get("PIPESHUB_DATA_DIR") or os.path.join(os.path.expanduser("~"), ".pipeshub"), "code-graph-scratch")
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def is_tmpfs(path: str) -> bool:
    try:
        with open("/proc/self/mountinfo") as f:
            best = ("", "")
            real = os.path.realpath(path)
            for line in f:
                parts = line.split()
                mount, fstype = parts[4], parts[parts.index("-") + 1]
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
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.path)
        with contextlib.suppress(OSError):
            os.close(self._fd)


def _claimed_by_others(directory: str) -> int:
    """Bytes live reservations in ``directory`` still have to write (their claim less what their file already holds)."""
    claimed = 0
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
                text = os.pread(fd, 128, 0).decode(errors="ignore").split()
                need = int(text[0]) if text and text[0].isdigit() else 0
                scratch = text[1] if len(text) > 1 else ""
                written = os.path.getsize(scratch) if scratch and os.path.exists(scratch) else 0
                claimed += max(0, need - written)
                continue
            with contextlib.suppress(FileNotFoundError):      # its owner is gone
                os.unlink(path)
        finally:
            os.close(fd)
    return claimed


def reserve_disk(directory: str, need: int, free: int) -> DiskReservation:
    """Claim ``need`` bytes of ``free``, or raise ``ScratchDiskUnavailable`` when the live builds' claims leave less."""
    gate = os.open(os.path.join(directory, ".ledger.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(gate, fcntl.LOCK_EX)           # admissions in this directory go one at a time
        others = _claimed_by_others(directory)
        if free - others < need:
            raise ScratchDiskUnavailable(
                f"{free} bytes free in {directory}, {others} of them claimed by running builds; this one needs about {need}")
        path = os.path.join(directory, f"{os.getpid()}-{secrets.token_hex(6)}.reserve")
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.write(fd, f"{need}".encode())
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
                 reservation: DiskReservation | None = None) -> None:
        if not allow_tmpfs and is_tmpfs(directory):
            raise RuntimeError(f"scratch directory {directory} is on tmpfs; the spill would live in memory")
        self.path = os.path.join(directory, f"{os.getpid()}-{secrets.token_hex(6)}.sqlite")
        self._reservation = reservation
        if reservation is not None:
            reservation.scratch = self.path
            os.pwrite(reservation._fd, f"{reservation.need} {self.path}".encode(), 0)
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
        self.db = sqlite3.connect(self.path, check_same_thread=False, factory=_CountingConnection)   # implicit transactions: writes batch up
        self._pending = 0
        self.statements = 0
        for pragma in ("journal_mode=OFF", "synchronous=OFF", "temp_store=FILE"):
            self.db.execute(f"PRAGMA {pragma}")
        self.lock = threading.RLock()
        self.cache_bytes = max(1, cache_bytes)
        self._tables = 0
        self.frozen = False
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

    def end_unit(self) -> None:
        """A unit is done: what it asked for is its working set; the next unit starts empty."""
        for table in self.tables:
            if table._seen is not None:
                table.distinct += len(table._seen)
                table._seen = set()

    def totals(self) -> dict[str, Any]:
        """Store calls and faults of every table, the writes the rows table took after ``freeze``, and (when tracked) the
        distinct keys the units asked for, in all and for the two tables that grow."""
        out: dict[str, Any] = {"reads": sum(t.reads for t in self.tables), "faults": sum(t.faults for t in self.tables),
                               "rows_late_sets": sum(t.late_sets for t in self.tables if t.label == "rows")}
        if self.track_distinct:
            out["distinct"] = sum(t.distinct for t in self.tables)
            out["distinct_by_table"] = {t.label or t.origin: t.distinct for t in self.tables if t.distinct}
        return out

    def report(self) -> list[dict[str, Any]]:
        """Per table: where it was made, cache bytes used against its cap, faults so far (for the build trace)."""
        return [{"t": t._t, "at": t.origin, "used": t._used, "cap": t._cap, "faults": t.faults, "cached": len(t._cache)}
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
        with contextlib.suppress(Exception):
            self.db.close()
        for suffix in ("", "-journal", ".lock"):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.path + suffix)
        with contextlib.suppress(OSError):
            os.close(self._lock_fd)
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

    def size(self, value: Any, pickled: int) -> int:  # noqa: ANN401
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


class SpillDict(MutableMapping):
    def __init__(self, store: ScratchStore, share: float) -> None:
        self._s = store
        self._t = store.table()
        self._share = share
        self._cap_epoch, self._cap_value = -1, 0
        # Values held beside the table for the length of one unit (never written, never evicted): see ``pin``.
        self._pinned: dict[str, Any] = {}
        self.reads = 0           # lookups (get, [], in) answered, hit or miss: the build's store calls
        self.late_sets = 0       # writes after ``ScratchStore.freeze`` (the table was meant to be write-once by then)
        self._seen: set[str] | None = set() if store.track_distinct else None     # keys read in the current unit
        self.distinct = 0        # sum over units of the distinct keys each read: the partition working set
        self.label = ""
        frame = sys._getframe(2)
        self.origin = f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}"
        store.tables.append(self)
        self._overhead = _Overhead()
        self._cache: OrderedDict[str, tuple[Any, int]] = OrderedDict()
        self._used = 0
        self._n = 0
        self.faults = 0
        # Until the first eviction the cache holds every entry, so a miss in it is a miss for good: no disk read.
        self._evicted = False
        self._dirty: dict[str, Any] = {}   # key -> original key; value is in the cache until flushed
        # After that, keys recently found absent (ladders probe the same missing names again and again).
        self._absent: OrderedDict[str, None] = OrderedDict()

    def disk_bytes(self) -> int:
        with self._s.lock:
            return int(self._s.db.execute(f"SELECT coalesce(sum(length(v)), 0) FROM {self._t}").fetchone()[0])

    @property
    def _cap(self) -> int:
        if self._cap_epoch != self._s.epoch:
            self._cap_epoch, self._cap_value = self._s.epoch, self._s.cap_of(self._share)
        return self._cap_value

    # -- cache
    def _remember(self, key: str, value: Any, size: int) -> None:  # key is encoded  # noqa: ANN401
        old = self._cache.pop(key, None)
        if old:
            self._used -= old[1]
        self._cache[key] = (value, size)
        self._used += size
        self._absent.pop(key, None)
        if self._used > self._cap:
            self.trim()

    def trim(self) -> None:
        """Evict down to the cap (a tenth below it, so the writes of the evicted entries go out in one batch, not one per
        entry). Also run when the cap itself shrinks (``ScratchStore.rebalance``): eviction otherwise happens only when an
        entry is added, and a table that is read from then on would keep what it held under its old, larger share."""
        if self._used <= self._cap:
            return
        self.flush()        # an entry leaves the cache only once it is on disk
        target = self._cap * 0.9
        while self._used > target and len(self._cache) > 1:
            _, (_, s) = self._cache.popitem(last=False)
            self._used -= s
            self._evicted = True

    def _disk(self, key: str) -> Any:  # noqa: ANN401
        with self._s.lock:
            row = self._s.db.execute(f"SELECT v FROM {self._t} WHERE k=?", (key,)).fetchone()
        return _MISSING if row is None else pickle.loads(row[0])[1]

    # -- mapping
    def get(self, key: Any, default: Any = None) -> Any:  # noqa: ANN401
        """``Mapping.get`` goes through ``__getitem__`` and an exception for every miss; a hit or a plain miss here costs neither."""
        key = key if key.__class__ is str else _enc(key)
        self.reads += 1
        if self._seen is not None:
            self._seen.add(key)
        if self._pinned and key in self._pinned:
            return self._pinned[key]
        hit = self._cache.get(key)
        if hit is not None:
            self._cache.move_to_end(key)
            return hit[0]
        if not self._evicted or key in self._absent:
            return default
        try:
            return self._read(key)
        except KeyError:
            return default

    def pin(self, key: Any, value: Any) -> None:  # noqa: ANN401
        """Answer ``key`` with ``value`` until ``unpin_all``, without writing it to the table: a unit's loaded facts."""
        self._pinned[key if key.__class__ is str else _enc(key)] = value

    def unpin_all(self) -> None:
        self._pinned.clear()

    def __getitem__(self, key: Any) -> Any:  # noqa: ANN401
        key = key if key.__class__ is str else _enc(key)
        self.reads += 1
        if self._seen is not None:
            self._seen.add(key)
        if self._pinned and key in self._pinned:
            return self._pinned[key]
        return self._read(key)

    def _read(self, key: str) -> Any:  # noqa: ANN401
        hit = self._cache.get(key)
        if hit is not None:
            self._cache.move_to_end(key)
            return hit[0]
        if not self._evicted or key in self._absent:
            raise KeyError(key)
        value = self._disk(key)
        if value is _MISSING:
            self._note_absent(key)
            raise KeyError(key)
        self.faults += 1
        pickled = len(pickle.dumps(value, 5)) if self._overhead.wants(value) else 0
        self._remember(key, value, self._overhead.size(value, pickled))
        return value

    def flush(self) -> None:
        if not self._dirty:
            return
        rows = [(k, pickle.dumps((orig, self._cache[k][0]), 5)) for k, orig in self._dirty.items() if k in self._cache]
        self._dirty.clear()
        with self._s.lock:
            self._s.db.executemany(f"INSERT OR REPLACE INTO {self._t} VALUES(?,?)", rows)
            self._s.wrote(len(rows))

    def __setitem__(self, key: Any, value: Any) -> None:  # noqa: ANN401
        original, key = key, _enc(key)
        if self._s.frozen:
            self.late_sets += 1
        self._remember(key, value, self._overhead.size(value, len(pickle.dumps(value, 5)) if self._overhead.wants(value) else 0))
        self._dirty[key] = original      # written out when the entry is evicted (or the table is read whole), not before
        self._n = -1

    def __delitem__(self, key: Any) -> None:  # noqa: ANN401
        key = _enc(key)
        self._dirty.pop(key, None)
        with self._s.lock:
            self._s.db.execute(f"DELETE FROM {self._t} WHERE k=?", (key,))
        old = self._cache.pop(key, None)
        if old:
            self._used -= old[1]
        self._n = -1

    def __contains__(self, key: object) -> bool:
        key = key if key.__class__ is str else _enc(key)
        self.reads += 1
        if self._seen is not None:
            self._seen.add(key)
        if key in self._cache or (self._pinned and key in self._pinned):
            return True
        if not self._evicted or key in self._absent:
            return False
        with self._s.lock:
            found = self._s.db.execute(f"SELECT 1 FROM {self._t} WHERE k=?", (key,)).fetchone() is not None
        if not found:
            self._note_absent(key)
        return found

    def _note_absent(self, key: str) -> None:
        self._absent[key] = None
        while len(self._absent) > max(1_000, self._cap // 200):
            self._absent.popitem(last=False)

    def __len__(self) -> int:
        self.flush()
        with self._s.lock:
            return self._s.db.execute(f"SELECT count(*) FROM {self._t}").fetchone()[0]

    def __bool__(self) -> bool:
        return bool(self._dirty) or bool(self._cache) or self._len_disk_nonzero()

    def _len_disk_nonzero(self) -> bool:
        with self._s.lock:
            return self._s.db.execute(f"SELECT 1 FROM {self._t} LIMIT 1").fetchone() is not None

    def __iter__(self) -> Iterator[str]:
        self.flush()
        with self._s.lock:
            keys = [pickle.loads(v)[0] for (v,) in self._s.db.execute(f"SELECT v FROM {self._t}")]
        return iter(keys)

    def items(self) -> ItemsView:
        return _Items(self)

    def values(self):  # noqa: ANN201
        for key in list(self):
            yield self[key]

    def prefetch(self, keys) -> None:  # noqa: ANN001
        """Read these keys from disk in a few queries instead of one by one when the ladder asks for them."""
        if not self._evicted:
            return
        want = []
        for key in keys:
            enc = _enc(key)
            if enc not in self._cache and enc not in self._absent:
                want.append(enc)
        for start in range(0, len(want), 500):
            chunk = want[start:start + 500]
            with self._s.lock:
                rows = self._s.db.execute(
                    f"SELECT k, v FROM {self._t} WHERE k IN ({','.join('?' * len(chunk))})", chunk).fetchall()
            found = set()
            for k, v in rows:
                value = pickle.loads(v)[1]
                found.add(k)
                self.faults += 1
                self._remember(k, value, self._overhead.size(value, 0))
            for k in chunk:
                if k not in found:
                    self._note_absent(k)

    def append(self, key: str, item: Any) -> None:  # noqa: ANN401
        """``d[key]`` is a list; add ``item`` to it (creating it)."""
        current = self.get(key)
        if current is None:
            current = []
        current.append(item)
        self[key] = current

    def add_to(self, key: str, item: Any) -> None:  # noqa: ANN401
        """``d[key]`` is a set; add ``item`` to it (creating it)."""
        current = self.get(key)
        if current is None:
            current = set()
        current.add(item)
        self[key] = current


class SpillMulti(SpillDict):
    """A key -> list mapping stored one row per item, so adding to a long list does not rewrite it.

    ``append`` is a single insert; ``[]`` reads the key's rows once and caches the list. Lists are not changed in
    place through ``[]`` (the copy is not written back): use ``append``.
    """

    def __init__(self, store: ScratchStore, share: float) -> None:
        super().__init__(store, share)
        self._pending_rows: list[tuple[str, str]] = []
        with store.lock:
            store.db.execute(f"DROP TABLE {self._t}")
            store.db.execute(f"CREATE TABLE {self._t}(k TEXT, v TEXT)")
            store.db.execute(f"CREATE INDEX {self._t}_k ON {self._t}(k)")

    def _rows(self, key: str) -> list:
        self.flush()
        with self._s.lock:
            return [v for (v,) in self._s.db.execute(f"SELECT v FROM {self._t} WHERE k=? ORDER BY rowid", (key,))]

    def flush(self) -> None:
        if not self._pending_rows:
            return
        rows, self._pending_rows = self._pending_rows, []
        with self._s.lock:
            self._s.db.executemany(f"INSERT INTO {self._t} VALUES(?,?)", rows)
            self._s.wrote(len(rows))

    def prefetch(self, keys) -> None:  # noqa: ANN001
        want = []
        for key in keys:
            enc = _enc(key)
            if enc not in self._cache and enc not in self._absent:
                want.append(enc)
        if not want:
            return
        self.flush()
        for start in range(0, len(want), 500):
            chunk = want[start:start + 500]
            with self._s.lock:
                rows = self._s.db.execute(
                    f"SELECT k, v FROM {self._t} WHERE k IN ({','.join('?' * len(chunk))}) ORDER BY rowid", chunk).fetchall()
            grouped: dict[str, list] = {}
            for k, v in rows:
                grouped.setdefault(k, []).append(v)
            for k in chunk:
                if k in grouped:
                    self.faults += 1
                    self._remember(k, grouped[k], sum(len(v) + 56 for v in grouped[k]) + 200)
                else:
                    self._note_absent(k)

    def append(self, key: Any, item: Any) -> None:  # noqa: ANN401
        key = _enc(key)
        self._pending_rows.append((key, item))
        if len(self._pending_rows) >= 4000:
            self.flush()
        hit = self._cache.get(key)
        if hit is not None:                      # keep a cached list current; an uncached one is read on demand
            hit[0].append(item)
            self._cache[key] = (hit[0], hit[1] + len(item) + 56)
            self._used += len(item) + 56
        self._absent.pop(key, None)

    def get(self, key: Any, default: Any = None) -> Any:  # noqa: ANN401
        key = key if key.__class__ is str else _enc(key)
        self.reads += 1
        if self._seen is not None:
            self._seen.add(key)
        hit = self._cache.get(key)
        if hit is not None:
            self._cache.move_to_end(key)
            return hit[0]
        if key in self._absent:
            return default
        try:
            return self[key]
        except KeyError:
            return default

    def __getitem__(self, key: Any) -> Any:  # noqa: ANN401
        key = key if key.__class__ is str else _enc(key)
        self.reads += 1
        if self._seen is not None:
            self._seen.add(key)
        hit = self._cache.get(key)
        if hit is not None:
            self._cache.move_to_end(key)
            return hit[0]
        if key in self._absent:
            raise KeyError(key)
        rows = self._rows(key)
        if not rows:
            self._note_absent(key)
            raise KeyError(key)
        self.faults += 1
        self._remember(key, rows, sum(len(v) + 56 for v in rows) + 200)
        return rows

    def __setitem__(self, key: Any, value: Any) -> None:  # noqa: ANN401
        key = _enc(key)
        self.flush()
        with self._s.lock:
            self._s.db.execute(f"DELETE FROM {self._t} WHERE k=?", (key,))
            self._s.db.executemany(f"INSERT INTO {self._t} VALUES(?,?)", [(key, v) for v in value])
            self._s.wrote()
        self._cache.pop(key, None)
        self._absent.pop(key, None)

    def __delitem__(self, key: Any) -> None:  # noqa: ANN401
        key = _enc(key)
        self.flush()
        with self._s.lock:
            self._s.db.execute(f"DELETE FROM {self._t} WHERE k=?", (key,))
        self._cache.pop(key, None)

    def __contains__(self, key: object) -> bool:
        key = key if key.__class__ is str else _enc(key)
        self.reads += 1
        if self._seen is not None:
            self._seen.add(key)
        if key in self._cache:
            return True
        if key in self._absent:
            return False
        self.flush()
        with self._s.lock:
            found = self._s.db.execute(f"SELECT 1 FROM {self._t} WHERE k=? LIMIT 1", (key,)).fetchone() is not None
        if not found:
            self._note_absent(key)
        return found

    def __len__(self) -> int:
        self.flush()
        with self._s.lock:
            return self._s.db.execute(f"SELECT count(DISTINCT k) FROM {self._t}").fetchone()[0]

    def __bool__(self) -> bool:
        self.flush()
        return self._len_disk_nonzero()

    def __iter__(self) -> Iterator[str]:
        self.flush()
        with self._s.lock:
            keys = [k for (k,) in self._s.db.execute(f"SELECT DISTINCT k FROM {self._t}")]
        return iter(keys)


class _Items(ItemsView):
    def __iter__(self):  # noqa: ANN204
        for key in list(self._mapping):
            yield key, self._mapping[key]


class SpillSet(MutableSet):
    def __init__(self, store: ScratchStore, share: float) -> None:
        self._d = SpillDict(store, share)

    def __contains__(self, key: object) -> bool:
        return key in self._d

    def __iter__(self) -> Iterator[str]:
        return iter(self._d)

    def __len__(self) -> int:
        return len(self._d)

    def __bool__(self) -> bool:
        return bool(self._d)

    def add(self, key: str) -> None:
        self._d[key] = True

    def update(self, keys) -> None:  # noqa: ANN001
        for key in keys:
            self.add(key)

    def prefetch(self, keys) -> None:  # noqa: ANN001
        self._d.prefetch(keys)

    def difference_update(self, keys) -> None:  # noqa: ANN001
        for key in list(keys):
            self.discard(key)

    def discard(self, key: str) -> None:
        if key in self._d:
            del self._d[key]
