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
import threading
from collections import OrderedDict
from collections.abc import ItemsView, Iterator, MutableMapping, MutableSet
from typing import Any

__all__ = ["ScratchStore", "SpillDict", "SpillSet", "scratch_dir", "sweep_stale"]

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


class ScratchStore:
    """One build's sqlite file. ``close`` removes it; the lock is held until then."""

    def __init__(self, directory: str, cache_bytes: int, allow_tmpfs: bool = False) -> None:
        if not allow_tmpfs and is_tmpfs(directory):
            raise RuntimeError(f"scratch directory {directory} is on tmpfs; the spill would live in memory")
        self.path = os.path.join(directory, f"{os.getpid()}-{secrets.token_hex(6)}.sqlite")
        self._lock_fd = os.open(self.path + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        for pragma in ("journal_mode=OFF", "synchronous=OFF", "temp_store=FILE"):
            self.db.execute(f"PRAGMA {pragma}")
        self.lock = threading.RLock()
        self.cache_bytes = max(1, cache_bytes)
        self._tables = 0
        self.closed = False

    def table(self) -> str:
        with self.lock:
            self._tables += 1
            name = f"t{self._tables}"
            self.db.execute(f"CREATE TABLE {name}(k TEXT PRIMARY KEY, v BLOB) WITHOUT ROWID")
            return name

    def dict(self, share: float = 1.0) -> SpillDict:
        return SpillDict(self, int(self.cache_bytes * share))

    def set(self, share: float = 1.0) -> SpillSet:
        return SpillSet(self, int(self.cache_bytes * share))

    def ordered(self, pairs) -> Iterator[str]:  # noqa: ANN001
        """Record ids in the order of their sort keys (``(key, record_id)`` pairs, taken once), read back in pages."""
        with self.lock:
            name = self.table()
            self.db.execute(f"DROP TABLE {name}")
            self.db.execute(f"CREATE TABLE {name}(k TEXT, v TEXT)")
            self.db.execute("BEGIN")
            self.db.executemany(f"INSERT INTO {name} VALUES(?,?)", pairs)
            self.db.execute("COMMIT")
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


def _enc(key: Any) -> str:
    if isinstance(key, str):
        return key
    if isinstance(key, tuple):
        return "\x00" + "\x1f".join(str(part) for part in key)
    return "\x01" + repr(key)


class SpillDict(MutableMapping):
    def __init__(self, store: ScratchStore, cache_bytes: int) -> None:
        self._s = store
        self._t = store.table()
        self._cap = cache_bytes
        self._cache: OrderedDict[str, tuple[Any, int]] = OrderedDict()
        self._used = 0
        self._n = 0
        self.faults = 0

    # -- cache
    def _remember(self, key: str, value: Any, size: int) -> None:  # key is encoded
        old = self._cache.pop(key, None)
        if old:
            self._used -= old[1]
        self._cache[key] = (value, size)
        self._used += size
        while self._used > self._cap and len(self._cache) > 1:
            _, (_, s) = self._cache.popitem(last=False)
            self._used -= s

    def _disk(self, key: str) -> Any:
        with self._s.lock:
            row = self._s.db.execute(f"SELECT v FROM {self._t} WHERE k=?", (key,)).fetchone()
        return _MISSING if row is None else pickle.loads(row[0])[1]  # noqa: S301 -- our own scratch file

    # -- mapping
    def __getitem__(self, key: Any) -> Any:
        key = _enc(key)
        hit = self._cache.get(key)
        if hit is not None:
            self._cache.move_to_end(key)
            return hit[0]
        value = self._disk(key)
        if value is _MISSING:
            raise KeyError(key)
        self.faults += 1
        self._remember(key, value, len(pickle.dumps(value, 5)))
        return value

    def __setitem__(self, key: Any, value: Any) -> None:
        original, key = key, _enc(key)
        blob = pickle.dumps((original, value), 5)
        with self._s.lock:
            cur = self._s.db.execute(f"INSERT OR REPLACE INTO {self._t} VALUES(?,?)", (key, blob))
            del cur
        self._remember(key, value, len(blob))
        self._n = -1

    def __delitem__(self, key: Any) -> None:
        key = _enc(key)
        with self._s.lock:
            self._s.db.execute(f"DELETE FROM {self._t} WHERE k=?", (key,))
        old = self._cache.pop(key, None)
        if old:
            self._used -= old[1]
        self._n = -1

    def __contains__(self, key: object) -> bool:
        key = _enc(key)
        if key in self._cache:
            return True
        with self._s.lock:
            return self._s.db.execute(f"SELECT 1 FROM {self._t} WHERE k=?", (key,)).fetchone() is not None

    def __len__(self) -> int:
        with self._s.lock:
            return self._s.db.execute(f"SELECT count(*) FROM {self._t}").fetchone()[0]

    def __iter__(self) -> Iterator[str]:
        with self._s.lock:
            keys = [pickle.loads(v)[0] for (v,) in self._s.db.execute(f"SELECT v FROM {self._t}")]  # noqa: S301
        return iter(keys)

    def items(self) -> ItemsView:
        return _Items(self)

    def values(self):  # noqa: ANN201
        for key in list(self):
            yield self[key]

    def append(self, key: str, item: Any) -> None:
        """``d[key]`` is a list; add ``item`` to it (creating it)."""
        current = self.get(key)
        if current is None:
            current = []
        current.append(item)
        self[key] = current

    def add_to(self, key: str, item: Any) -> None:
        """``d[key]`` is a set; add ``item`` to it (creating it)."""
        current = self.get(key)
        if current is None:
            current = set()
        current.add(item)
        self[key] = current


class _Items(ItemsView):
    def __iter__(self):  # noqa: ANN204
        for key in list(self._mapping):
            yield key, self._mapping[key]


class SpillSet(MutableSet):
    def __init__(self, store: ScratchStore, cache_bytes: int) -> None:
        self._d = SpillDict(store, cache_bytes)

    def __contains__(self, key: object) -> bool:
        return key in self._d

    def __iter__(self) -> Iterator[str]:
        return iter(self._d)

    def __len__(self) -> int:
        return len(self._d)

    def add(self, key: str) -> None:
        self._d[key] = True

    def update(self, keys) -> None:  # noqa: ANN001
        for key in keys:
            self.add(key)

    def difference_update(self, keys) -> None:  # noqa: ANN001
        for key in list(keys):
            self.discard(key)

    def discard(self, key: str) -> None:
        if key in self._d:
            del self._d[key]
