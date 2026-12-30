"""The nodes that inherit permissions from a set of seeds, walked a level at a time in bounded statements.

One statement over the whole walk holds its whole result and a set of every node it passed in the database's transaction
memory, so cost followed the size of the connector. Here every statement is bounded by ``WalkBounds``: parents are packed
into statements by their number of children (a count the store keeps, read with the node), each statement returns at most a
page of children, and a parent with more is read in pages.

Cost: a node with no children (nearly every record) is returned as its result alone, with no id, flag or count, and is never
looked at again; only nodes with children are carried to the next level. A level is therefore one pass over each parent's
children. A parent with more children than a page is read in pages, each time expanding all its children (no index orders them), so
a hub of several pages costs more than linearly in its size (measured: 1M children 3.4 s, 2M 16 s) and its first statement may be
refused for memory and split; a reader that can name its children by id passes ``read_parent`` instead, and the parent is read once:
its ids first (``collect_ids``), then its children a chunk of ids at a time (``read_by_ids``).

Guarantee: the same set as a single read-committed statement ``(seed)<-[:INHERIT_PERMISSIONS*0..depth]-(r)`` returns, and no
stronger. A node no writer touches while the walk runs is found. A node moved between its old and its new parent at the moment
the walk is between the two may be missed, as it may be by the single statement. A reader may read a parent's two edge chains one
after the other (Neo4j's set plan reads the hierarchy chain whole, then the inheritance chain): a child whose edges are written in
between, a window as long as the first read (about a second at a million children), may then be missed too. A parent read by ``read_parent`` misses a child added after its ids were read, and a child deleted or
moved away before its chunk is read is dropped, as a later page would drop it. Whatever the walk
returns is decided again per record by ``check_access``, so a hit can never be an over-admit.
"""

from __future__ import annotations

from array import array
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class WalkBounds:
    """The declared bound of each statement of a walk."""

    frontier_chunk: int = 1000  # parents (and seeds) one statement reads
    child_page: int = 250000  # children one statement returns. Parents are packed into statements up to it; a parent with more is paged
    # children one page of a paged parent returns (None: ``child_page``), for a reader whose paged statement holds more a child
    paged_page: int | None = None


DEFAULT_BOUNDS = WalkBounds()


@dataclass(frozen=True)
class Node:
    """A node that has children, so is carried to the next level: its id, whether it is a result, what a result carries, and
    how many children it has (a count the store keeps, read with the node)."""

    id: str
    matched: bool
    degree: int
    payload: tuple[Any, ...] = ()


@dataclass
class Read:
    """What one statement returned: the nodes with children, the results that have none (their payloads), and for a page the
    id of the last child read and how many children the page held."""

    inner: list[Node] = field(default_factory=list)
    leaves: list[tuple[Any, ...]] = field(default_factory=list)
    last: str = ""
    count: int = 0


# Reads the nodes with these ids themselves (the seeds, level 0).
ReadNodes = Callable[[Sequence[str]], Awaitable[Read]]
# Reads the children of these parents. With ``page`` None, all of them, in one pass (a node more than one of the parents has comes
# once for each, and a reader may return a child joined to its parent by two edges twice). With a page: in ascending node id, after
# ``after``, at most ``page`` of them; ``count`` and ``last`` say how many children the page read, which may be more than it returns
# (a reader may check part of what it reads only on the page).
ReadChildren = Callable[[Sequence[str], str, int | None], Awaitable[Read]]
# Reads every child of one parent with ``degree`` children, handing what it reads to ``take`` a statement at a time.
ReadParent = Callable[[str, int, Callable[[Read], None]], Awaitable[None]]


class StatementTooLarge(Exception):
    """The store refused a statement for the memory it needs (its per-transaction cap). The walk then reads the same children in
    smaller statements: what it was told about their size was an estimate."""


async def collect_ids(ids_of: Callable[[int, int], Awaitable[Sequence[int]]], partitions: int, most: int) -> array:
    """The ids ``ids_of(k, j)`` answers for ``j`` in ``range(k)`` (the ``j``-th of ``k`` parts of a parent's children), held as signed
    64-bit integers: 8 bytes each, where the driver's list of ints costs 40. A part the store refuses for memory doubles ``k`` and
    reads all parts again (``most``: the children there are; one id a part is as small as a part gets). No id is de-duplicated: a
    child joined by two edges is read twice, as a page reads it."""
    while True:
        ids = array("q")
        try:
            for j in range(partitions):
                ids.extend(await ids_of(partitions, j))
            return ids
        except StatementTooLarge:
            if partitions >= most:
                raise
            partitions *= 2


async def read_by_ids(ids: array, read_chunk: Callable[[list[int]], Awaitable[Read]], size: int, take: Callable[[Read], None]) -> None:
    """The children of ``ids``, ``size`` at a time (the driver is sent a list a chunk, not the whole array); a chunk the store refuses
    for memory is read again in half the size."""
    start = 0
    while start < len(ids):
        chunk = ids[start : start + size].tolist()
        try:
            got = await read_chunk(chunk)
        except StatementTooLarge:
            if size <= 1:
                raise
            size = max(1, size // 2)
            continue
        finally:
            sent = len(chunk)
            chunk.clear()  # the driver's result keeps the parameters until a full collection: let it keep an empty list
        take(got)
        start += sent


async def read_by_ids_or_pages(
    ids_of: Callable[[int, int], Awaitable[Sequence[int]]], partitions: int, degree: int,
    read_chunk: Callable[[list[int]], Awaitable[Read]], size: int, take: Callable[[Read], None],
    read_in_pages: Callable[[], Awaitable[None]],
) -> None:
    """A parent's children by their ids, or in pages when its ids cannot be read: ``degree`` was read before the ids, so a parent that has
    grown, or a partition the store still refuses at that bound, ends ``collect_ids`` in ``StatementTooLarge``. No child has been handed on
    by then, so the pages are read whole; after the first chunk, a failure is the walk's (children were delivered)."""
    try:
        ids = await collect_ids(ids_of, partitions, degree)
    except StatementTooLarge:
        await read_in_pages()
        return
    await read_by_ids(ids, read_chunk, size, take)


def _chunks(items: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def _statements(parents: Sequence[str], degrees: dict[str, int], page: int, most: int) -> Iterable[tuple[Sequence[str], bool]]:
    """The reads of one level: parents packed in order into groups of at most ``page`` children and ``most`` parents, each read in
    one pass, and a parent with more than ``page`` children alone and paged."""
    group: list[str] = []
    size = 0
    for parent in parents:
        degree = degrees[parent]
        if degree > page:
            if group:
                yield group, False
                group, size = [], 0
            yield [parent], True
            continue
        if group and (size + degree > page or len(group) >= most):
            yield group, False
            group, size = [], 0
        group.append(parent)
        size += degree
    if group:
        yield group, False


async def read_pages(
    read_page: Callable[[str, int], Awaitable[Read]], page: int, take: Callable[[Read], Awaitable[None] | None], *,
    done: Callable[[], bool] | None = None,
) -> None:
    """Every page of one read in ascending node id, each after the last id of the page before, handed to ``take`` (awaited when
    it returns an awaitable); a page the store refuses for memory is read again in smaller pages. Stops early once ``done()``."""
    after = ""
    while True:
        try:
            got = await read_page(after, page)
        except StatementTooLarge:
            if page <= 1:
                raise
            page = max(1, page // 2)  # the same rows, in smaller pages
            continue
        taken = take(got)
        if taken is not None:
            await taken
        if got.count < page or (done is not None and done()):
            return
        if got.last <= after:  # a cursor that does not move would read the same page for ever
            raise RuntimeError(f"the page after {after!r} ended at {got.last!r}: the cursor did not advance")
        after = got.last


async def walk_inheritance(
    seeds: Iterable[str],
    read_nodes: ReadNodes,
    read_children: ReadChildren,
    *,
    depth: int,
    bounds: WalkBounds = DEFAULT_BOUNDS,
    read_parent: ReadParent | None = None,
) -> list[tuple[Any, ...]]:
    """The payload of every matched node among the seeds and everything within ``depth`` inheritance steps below them. A node with
    children comes once; a node without comes once each time a read returned it (under two parents, or twice under one: the caller
    keeps one). A parent with more children than a page, and a single parent the store refuses whole, is read by ``read_parent`` when
    given, in pages of ``read_children`` otherwise."""
    if bounds.frontier_chunk < 1 or bounds.child_page < 1 or (bounds.paged_page is not None and bounds.paged_page < 1):
        raise ValueError("a walk's bounds must be positive")
    seeds = list(dict.fromkeys(seeds))
    visited: set[str] = set()  # the nodes with children already read (a leaf is never read again)
    found: list[tuple[Any, ...]] = []  # results in the order found; a leaf under two parents comes twice, a node with children once
    degrees: dict[str, int] = {}  # the nodes of the frontier, which have children, and how many

    def take(read: Read, below: dict[str, int]) -> None:
        found.extend(read.leaves)
        for node in read.inner:
            if node.id in visited:
                continue
            visited.add(node.id)
            below[node.id] = node.degree
            if node.matched:
                found.append(node.payload)

    try:
        for chunk in _chunks(seeds, bounds.frontier_chunk):
            take(await read_nodes(chunk), degrees)

        async def read_paged(parent: str, degree: int, page: int, below: dict[str, int]) -> None:
            if read_parent is not None:
                await read_parent(parent, degree, lambda got: take(got, below))
                return
            await read_pages(lambda after, size: read_children([parent], after, size), page, lambda got: take(got, below))

        async def read_group(parents: Sequence[str], below: dict[str, int]) -> None:
            try:
                take(await read_children(parents, "", None), below)
            except StatementTooLarge:
                if len(parents) > 1:  # a smaller group, then each parent alone, then a parent in pages
                    half = len(parents) // 2
                    await read_group(parents[:half], below)
                    await read_group(parents[half:], below)
                else:
                    await read_paged(parents[0], degrees[parents[0]], max(1, degrees[parents[0]] // 2), below)

        for _ in range(depth):
            if not degrees:
                break
            below: dict[str, int] = {}
            for parents, paged in _statements(list(degrees), degrees, bounds.child_page, bounds.frontier_chunk):
                if paged:
                    await read_paged(parents[0], degrees[parents[0]], bounds.paged_page or bounds.child_page, below)
                else:
                    await read_group(parents, below)
            degrees = below
        return found
    finally:
        found = []  # read_group refers to itself, so these closures wait for a full collection: not with the result
