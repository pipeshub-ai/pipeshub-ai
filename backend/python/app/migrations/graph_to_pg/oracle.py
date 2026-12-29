"""Is the copy equal to the source? A fold per (kind, collection, bucket) over the union of both sides' collections, then, for the buckets
that differ only, a second read that names the rows: missing on PostgreSQL, extra there, changed, or collapsed (two source rows, one key).
The second read is bounded: a collection with many differing buckets is reported by its bucket count instead.

``access_parity`` asks the product's own access check on both stores for the same users and nodes.
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import TYPE_CHECKING, Any

from app.core.org_context import for_org
from app.migrations.graph_to_pg.model import (
    ACCESS_ROWS,
    Fold,
    Row,
    access_digest,
    bucket,
    digest,
    entry,
)
from app.migrations.graph_to_pg.pg import JOB

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Collection, Iterable

    from app.migrations.graph_to_pg.pg import PgGraphReader
    from app.migrations.graph_to_pg.ports import SourceGraphReader
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

PAGE = 5000
DIFFS_PER_COLL = 100
BAD_BUCKETS = 8            # of 256: more differing buckets in one collection is reported as counts, without naming rows


async def _source_rows(reader: SourceGraphReader, page: int, read: dict[str, int] | None = None) -> AsyncIterator[Row]:
    """Every source row, stream by stream; ``read`` counts them per stream."""
    for s in await reader.streams():
        after: str | None = None
        while True:
            p = await reader.page(s, after, page)
            if read is not None:
                read[s.name] = read.get(s.name, 0) + len(p.rows)
            for r in p.rows:
                yield r
            if p.after is None:
                break
            after = p.after


async def _pg_rows(pg: PgGraphReader, colls: Iterable[tuple[str, str]], page: int) -> AsyncIterator[Row]:
    for kind, coll in sorted(colls):
        after = None
        while True:
            rows, after = await pg.page(kind, coll, after, page)
            for r in rows:
                yield r
            if after is None:
                break


async def _fold(rows: AsyncIterator[Row]) -> dict[tuple[str, str], list[Fold]]:
    out: dict[tuple[str, str], list[Fold]] = defaultdict(lambda: [Fold() for _ in range(256)])
    async for r in rows:
        out[(r.kind, r.coll)][bucket(r)].add(digest(r))
    return out


async def _digests(rows: AsyncIterator[Row], wanted: Callable[[Row], bool]) -> dict[str, tuple[int, list[int], set[int]]]:
    """Per row: its bucket, its digests, and what its access is read from (two values: rows that give different access)."""
    out: dict[str, tuple[int, list[int], set[int]]] = {}
    async for r in rows:
        if wanted(r):
            _, digests, access = out.setdefault(r.ident, (bucket(r), [], set()))
            digests.append(digest(r))
            access.add(access_digest(r))
    return out


def _classify(ident: str, want: list[int], got: list[int], *, same_access: bool = True) -> tuple[str, list[tuple[str, str, str]]] | None:
    """The difference of one row and the accept-list entries that cover it (all of them must be in the list); None when equal."""
    if sorted(want) == sorted(got):
        return None          # the same rows, read in another order (two grants of a pair written in one call both stand)
    if len(want) > 1 and len(set(want)) == 1 and got == want[:1]:
        return "collapsed_equal", []      # the same row twice: nothing is lost
    if len(want) > 1 and got and set(got) <= set(want):
        if not same_access and set(got) == set(want):
            return "collapsed_equal", []      # only a repeated row is gone: every different one still stands
        if not same_access:      # the kept row does not stand for the lost one: told from the rows, so it holds without the copy's job too
            return "missing", [entry(ident, "missing", w) for w in sorted(set(want) - set(got))]
        # PostgreSQL kept some of the source's own rows. The entries are those rows, the kept ones among them, so a reviewed collapse
        # covers no other content: another document, an extra row or no row at all is changed or missing below.
        return "collapsed", [entry(ident, "collapsed", w) for w in sorted(set(want))]
    if not got:
        return "missing", [entry(ident, "missing", w) for w in sorted(set(want))]
    if not want:
        return "extra", [entry(ident, "extra", *sorted(got))]
    return "changed", [entry(ident, "changed", *sorted(want), *sorted(got))]


INSTEAD = "cannot be accepted: correct the row in the source, then copy again (after reset --wipe-target, if a copy had begun)"


def acceptable(e: tuple[str, str, str]) -> bool:
    """Whether an accept list may cover this entry at all."""
    return e[1] != "missing" or ident_coll(e[0]) not in ACCESS_ROWS


def covered(e: tuple[str, str, str], accept: Collection[tuple[str, str, str]]) -> bool:
    return e in accept and acceptable(e)


async def verify(reader: SourceGraphReader, pg: PgGraphReader, *, accept: frozenset[tuple[str, str, str]] = frozenset(),
                 page: int = PAGE) -> dict[str, Any]:
    """``ok`` only when every collection holds the same rows on both sides, but for the differences ``accept`` names (``model.entry``)."""
    read: dict[str, int] = {}
    src = await _fold(_source_rows(reader, page, read))
    # Both sides are compared as paging reads them: a source row paging never reaches would be missing from both.
    counts = {s.name: await reader.count(s) for s in await reader.streams()}
    unread = {name: {"source": n, "read": read.get(name, 0)} for name, n in counts.items() if n != read.get(name, 0)}
    dst_census = await pg.census()
    dst = await _fold(_pg_rows(pg, dst_census, page))
    colls = sorted(set(src) | set(dst))
    empty = [Fold() for _ in range(256)]
    bad = {c: {b for b in range(256) if src.get(c, empty)[b] != dst.get(c, empty)[b]} for c in colls}
    bad = {c: b for c, b in bad.items() if b}
    # Many differing buckets is one systematic difference: name no rows (a second read would hold most of the collection) and say where.
    wide = {c: len(b) for c, b in bad.items() if len(b) > BAD_BUCKETS}
    named = {c: b for c, b in bad.items() if c not in wide}
    diffs: list[dict[str, Any]] = []
    unexplained, unexplained_buckets = 0, []
    if named:
        def wanted(r: Row) -> bool:
            return bucket(r) in named.get((r.kind, r.coll), ())
        s = await _digests(_source_rows(reader, page), wanted)
        d = await _digests(_pg_rows(pg, [c for c in named if c in dst_census], page), wanted)
        per_coll: dict[tuple[str, str], int] = defaultdict(int)
        explained: set[tuple[tuple[str, str], int]] = set()
        for ident in sorted(set(s) | set(d)):
            b, want, access = s.get(ident, (None, [], set()))
            b2, got, _ = d.get(ident, (None, [], set()))
            found = _classify(ident, want, got, same_access=len(access) < 2)
            if found is None:
                continue
            what, entries = found
            coll = ident_coll(ident)
            explained.add((coll, b if b is not None else b2))
            ok = all(covered(e, accept) for e in entries)
            unexplained += not ok
            per_coll[coll] += 1
            if per_coll[coll] <= DIFFS_PER_COLL or (ok and entries):
                diffs.append({"row": ident, "diff": what, "accepted": ok, "entries": [dict(zip(("row", "diff", "digest"), e, strict=True)) for e in entries],
                              **({} if all(map(acceptable, entries)) else {"instead": INSTEAD})})
        # A bucket that differs while no row in it does: a read that did not repeat. Nothing names it, so nothing can accept it.
        unexplained_buckets = [f"{k}:{c}:{b}" for (k, c), bs in named.items() for b in sorted(bs) if ((k, c), b) not in explained]
    return {
        "ok": unexplained == 0 and not wide and not unexplained_buckets and not unread,
        "collections": {f"{k}:{c}": {"source": sum(f.n for f in src.get((k, c), empty)), "target": sum(f.n for f in dst.get((k, c), empty))}
                        for k, c in colls},
        "diffs": diffs,
        "unexplained": unexplained,
        "unexplained_buckets": unexplained_buckets,
        "wide": {f"{k}:{c}": n for (k, c), n in wide.items()},
        "unread_rows": unread,
    }


def ident_coll(ident: str) -> tuple[str, str]:
    kind, coll, *_ = json.loads(ident)      # msgspec refuses the escape of an unpaired surrogate
    return kind, coll


async def access_parity(source: IGraphDBProvider, target: IGraphDBProvider, org: str, sample: dict[str, list[str]]) -> dict[str, Any]:
    """For each sampled user and its nodes, the nodes the target admits and the source does not (``over``: an over-share) and the reverse
    (``under``). ``admitted`` counts the pairs the source admits: a sample where it is 0 checked nothing anyone can open."""
    over = under = admitted = 0
    examples: list[dict[str, str]] = []
    for u, node_ids in sample.items():
        with for_org(org, job=JOB):
            a = await source.check_access(u, org, node_ids=node_ids)
            b = await target.check_access(u, org, node_ids=node_ids)
        got_a, got_b = set(a.node_ids) - set(a.placeholder_ids), set(b.node_ids) - set(b.placeholder_ids)
        admitted += len(got_a)
        for n in sorted(got_a ^ got_b):
            over, under = over + (n in got_b), under + (n in got_a)
            if len(examples) < 20:
                examples.append({"user": u, "node": n, "class": "over" if n in got_b else "under"})
    return {"users": len(sample), "pairs": sum(len(v) for v in sample.values()), "admitted": admitted, "over": over, "under": under,
            "examples": examples}
