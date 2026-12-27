"""What PipesHub stores of one project's issues (or merge requests), in compact arrays, for the deleted-item check.

The check walks the stored iids in order and asks GitLab about them 100 at a time, so it needs the whole set at
once, in iid order, cheaply: about 110 bytes a row (``array('q')`` for the iid and the two times, a byte of flags,
and the record key). A dict per row would be three times that at 500,000 rows.

Two rows that parse to one iid (an unfixed URL parse, or a namespace named ``issues``) are both dropped from the
arrays and kept in ``shared``: the check never looks either up, because a lookup of the wrong iid could remove an
item that exists.

The index is read from the graph in full only when it must be (see ``DeletedWorkItems._index``); between reads it
follows this connector's own writes. A stale index costs calls and never removes anything: removal always needs
GitLab's own 404 for the item.
"""

from __future__ import annotations

import asyncio
import itertools
import weakref
from array import array
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

LIVE = 0
TRASHED_BY_CONNECTOR = 1   # the check or a sync put it in the trash: GitLab showing it again brings it back
TRASHED_BY_USER = 2        # a person put it there: it stays there

UNKNOWN_TIME = -1


class StoredIndex:
    """Stored rows of one project and kind, sorted by iid. Times are epoch milliseconds."""

    def __init__(self) -> None:
        self.iids = array("q")
        self.created = array("q")
        self.modified = array("q")
        self.flags = bytearray()
        self.keys: list[str] = []
        self.shared: set[int] = set()
        self.built_at = 0           # when the graph was read for it, epoch ms
        self.pass_no = -1           # the D pass (``passes`` of the state) it was read for
        self._live = 0

    @classmethod
    def build(cls, rows: Iterable[tuple[int, str, int, int, int]], now_ms: int, pass_no: int) -> StoredIndex:
        """``rows``: (iid, key, created, modified, flag). Rows sharing an iid are dropped and listed in ``shared``."""
        index = cls()
        raw_iids, raw_created, raw_modified, raw_flags = array("q"), array("q"), array("q"), bytearray()
        raw_keys: list[str] = []
        for iid, key, created, modified, flag in rows:
            raw_iids.append(iid)
            raw_created.append(created)
            raw_modified.append(modified)
            raw_flags.append(flag)
            raw_keys.append(key)
        order = sorted(range(len(raw_iids)), key=raw_iids.__getitem__)
        previous = None
        for i in order:
            iid = raw_iids[i]
            if iid == previous:
                if iid not in index.shared:    # the second row of an iid: drop the first one as well
                    index.shared.add(iid)
                    index._drop(len(index.iids) - 1)
                continue
            index.iids.append(iid)
            index.created.append(raw_created[i])
            index.modified.append(raw_modified[i])
            index.flags.append(raw_flags[i])
            index.keys.append(raw_keys[i])
            if raw_flags[i] == LIVE:
                index._live += 1
            previous = iid
        index.built_at = now_ms
        index.pass_no = pass_no
        return index

    def __len__(self) -> int:
        return len(self.iids)

    @property
    def live_count(self) -> int:
        return self._live

    @property
    def max_iid(self) -> int:
        return self.iids[-1] if self.iids else 0

    def pos(self, iid: int) -> int:
        i = bisect_left(self.iids, iid)
        return i if i < len(self.iids) and self.iids[i] == iid else -1

    def flag(self, iid: int) -> int | None:
        """The stored state of ``iid``; ``None`` when no row has it (or two rows share it: see ``shared``)."""
        i = self.pos(iid)
        return None if i < 0 else self.flags[i]

    def row(self, iid: int) -> tuple[str, int, int, int] | None:
        """(key, created, modified, flag) of ``iid``'s row."""
        i = self.pos(iid)
        return None if i < 0 else (self.keys[i], self.created[i], self.modified[i], self.flags[i])

    def next_live(self, after_iid: int, limit: int) -> list[int]:
        """Up to ``limit`` live iids greater than ``after_iid``, in order."""
        out: list[int] = []
        i = bisect_right(self.iids, after_iid)
        n = len(self.iids)
        while i < n and len(out) < limit:
            if self.flags[i] == LIVE:
                out.append(self.iids[i])
            i += 1
        return out

    def live_in_range(self, created_range: tuple[int, int]) -> list[int]:
        """Live iids whose created time can lie inside ``created_range`` (see ``can_be_in_range``)."""
        lo, hi = created_range
        return [self.iids[i] for i in range(len(self.iids))
                if self.flags[i] == LIVE and can_be_in_range(self.created[i], lo, hi)]

    def live_outside_range(self, created_range: tuple[int, int]) -> list[int]:
        """Live iids whose created time is certainly outside ``created_range`` (rows with no time are never listed)."""
        lo, hi = created_range
        return [self.iids[i] for i in range(len(self.iids))
                if self.flags[i] == LIVE and self.created[i] != UNKNOWN_TIME and not can_be_in_range(self.created[i], lo, hi)]

    def mark(self, iid: int, flag: int) -> None:
        i = self.pos(iid)
        if i < 0 or self.flags[i] == flag:
            return
        self._live += (flag == LIVE) - (self.flags[i] == LIVE)
        self.flags[i] = flag

    def add(self, iid: int, key: str, created: int, modified: int) -> None:
        """A row this connector just wrote. An iid already held by another row makes both shared."""
        if iid in self.shared:
            return
        i = bisect_left(self.iids, iid)
        if i < len(self.iids) and self.iids[i] == iid:
            if self.keys[i] != key:
                self.shared.add(iid)
                self._drop(i)
                return
            self.created[i], self.modified[i] = created, modified
            self.mark(iid, LIVE)
            return
        self.iids.insert(i, iid)
        self.created.insert(i, created)
        self.modified.insert(i, modified)
        self.flags.insert(i, LIVE)
        self.keys.insert(i, key)
        self._live += 1

    def _drop(self, i: int) -> None:
        if self.flags[i] == LIVE:
            self._live -= 1
        del self.iids[i], self.created[i], self.modified[i], self.flags[i], self.keys[i]


def can_be_in_range(created_ms: int, lo: int, hi: int) -> bool:
    """Whether an item created at ``created_ms`` may lie inside [lo, hi] (``-1``: that end is open).

    GitLab's GraphQL answers times in whole seconds, and the connector stores whole seconds too, while a bound
    can be finer: a time read as ``t`` means an instant in [t, t + 999 ms]. An item is out only when no instant
    of that second is inside, so a second-precision time never removes or skips an item that is in range.
    """
    if created_ms == UNKNOWN_TIME:
        return True
    return (lo < 0 or created_ms + 999 >= lo) and (hi < 0 or created_ms <= hi)


class _Book:
    """One connector's indexes, by (project id, kind label). Held by the connector; the registry only evicts."""

    def __init__(self) -> None:
        self.items: dict[tuple[int, str], StoredIndex] = {}
        self.read_failed: set[tuple[int, str]] = set()
        self.reads: dict[tuple[int, str], int] = {}


_TOKENS = itertools.count()
_LRU: OrderedDict[int, tuple[weakref.ref[_Book], tuple[int, str]]] = OrderedDict()
_TOKEN_OF: weakref.WeakKeyDictionary[StoredIndex, int] = weakref.WeakKeyDictionary()


def book_of(connector: object) -> _Book:
    book = getattr(connector, "_deletion_book", None)
    if not isinstance(book, _Book):
        book = _Book()
        connector._deletion_book = book  # type: ignore[attr-defined]
    return book


def remember(book: _Book, key: tuple[int, str], index: StoredIndex, cap_rows: int) -> None:
    """Keep ``index``; past ``cap_rows`` rows in the process, the least recently used indexes are dropped (their
    connector reads them again on its next run)."""
    old = book.items.get(key)
    if old is not None:
        token = _TOKEN_OF.pop(old, None)
        if token is not None:
            _LRU.pop(token, None)
    book.items[key] = index
    token = next(_TOKENS)
    _TOKEN_OF[index] = token
    _LRU[token] = (weakref.ref(book), key)
    _evict(cap_rows, keep=token)


def touch(index: StoredIndex) -> None:
    token = _TOKEN_OF.get(index)
    if token is not None and token in _LRU:
        _LRU.move_to_end(token)


def _evict(cap_rows: int, keep: int) -> None:
    for token, (ref, key) in list(_LRU.items()):        # entries of connectors that are gone, or of replaced indexes
        book = ref()
        if book is None or key not in book.items:
            del _LRU[token]

    def total() -> int:
        rows = 0
        for ref, key in _LRU.values():
            book = ref()
            if book is not None and key in book.items:
                rows += len(book.items[key])
        return rows

    rows = total()
    for token in list(_LRU):
        if rows <= cap_rows or token == keep:
            break
        ref, key = _LRU.pop(token)
        book = ref()
        if book is not None and key in book.items:
            rows -= len(book.items[key])
            book.items.pop(key).built_at = 0


_REFRESH_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def refresh_lock() -> asyncio.Semaphore:
    """One index read at a time per process: the read of a large project peaks at hundreds of MB."""
    loop = asyncio.get_running_loop()
    lock = _REFRESH_LOCKS.get(loop)
    if lock is None:
        lock = _REFRESH_LOCKS[loop] = asyncio.Semaphore(1)
    return lock
