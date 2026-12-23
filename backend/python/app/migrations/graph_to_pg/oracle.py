"""Is the copy equal to the source? A fold per (kind, collection, bucket) over the union of both sides' collections, then, for the buckets
that differ only, a second read that names the rows: missing on PostgreSQL, extra there, changed, or collapsed (two source rows, one key).

``access_parity`` asks the product's own access check on both stores for the same users and nodes.
"""
from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

import msgspec

from app.core.org_context import for_org
from app.migrations.graph_to_pg.model import Fold, Row, bucket, digest
from app.migrations.graph_to_pg.pg import JOB

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterable

    from app.migrations.graph_to_pg.pg import PgGraphReader
    from app.migrations.graph_to_pg.ports import SourceGraphReader
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

PAGE = 5000
DIFFS_PER_COLL = 100


async def _source_rows(reader: SourceGraphReader, page: int) -> AsyncIterator[Row]:
    for s in await reader.streams():
        after: str | None = None
        while True:
            p = await reader.page(s, after, page)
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


async def _digests(rows: AsyncIterator[Row], wanted: Callable[[Row], bool]) -> dict[str, list[int]]:
    out: dict[str, list[int]] = defaultdict(list)
    async for r in rows:
        if wanted(r):
            out[r.ident].append(digest(r))
    return out


async def verify(reader: SourceGraphReader, pg: PgGraphReader, *, accept: frozenset[str] = frozenset(), page: int = PAGE) -> dict[str, Any]:
    """``ok`` only when every collection holds the same rows on both sides, but for the rows named in ``accept``."""
    src = await _fold(_source_rows(reader, page))
    dst_census = await pg.census()
    dst = await _fold(_pg_rows(pg, dst_census, page))
    colls = sorted(set(src) | set(dst))
    empty = [Fold() for _ in range(256)]
    bad = {c: {b for b in range(256) if src.get(c, empty)[b] != dst.get(c, empty)[b]} for c in colls}
    bad = {c: b for c, b in bad.items() if b}
    diffs: list[dict[str, Any]] = []
    if bad:
        def wanted(r: Row) -> bool:
            return bucket(r) in bad.get((r.kind, r.coll), ())
        s = await _digests(_source_rows(reader, page), wanted)
        d = await _digests(_pg_rows(pg, [c for c in bad if c in dst_census], page), wanted)
        per_coll: dict[tuple[str, str], int] = defaultdict(int)
        for ident in sorted(set(s) | set(d)):
            got, want = d.get(ident, []), s.get(ident, [])
            if len(want) > 1 and got and all(w == got[0] for w in want):
                diffs.append({"row": ident, "diff": "collapsed_equal", "accepted": True})      # the same row twice: nothing is lost
                continue
            if len(want) > 1:
                what = "collapsed"
            elif not got:
                what = "missing"
            elif not want:
                what = "extra"
            elif got != want:
                what = "changed"
            else:
                continue
            coll = ident_coll(ident)
            per_coll[coll] += 1
            if per_coll[coll] <= DIFFS_PER_COLL or ident in accept:
                diffs.append({"row": ident, "diff": what, "accepted": ident in accept})
        unexplained = sum(per_coll.values()) - sum(1 for x in diffs if x["accepted"] and x["diff"] != "collapsed_equal")
    else:
        unexplained = 0
    return {
        "ok": unexplained == 0,
        "collections": {f"{k}:{c}": {"source": sum(f.n for f in src.get((k, c), empty)), "target": sum(f.n for f in dst.get((k, c), empty))}
                        for k, c in colls},
        "diffs": diffs,
        "unexplained": unexplained,
    }


def ident_coll(ident: str) -> tuple[str, str]:
    kind, coll, *_ = msgspec.json.decode(ident)
    return kind, coll


async def access_parity(source: IGraphDBProvider, target: IGraphDBProvider, org: str, users: list[str], node_ids: list[str]) -> dict[str, Any]:
    """For each user, the nodes the target admits and the source does not (``over``: an over-share) and the reverse (``under``)."""
    over = under = 0
    examples: list[dict[str, str]] = []
    for u in users:
        with for_org(org, job=JOB):
            a = await source.check_access(u, org, node_ids=node_ids)
            b = await target.check_access(u, org, node_ids=node_ids)
        got_a, got_b = set(a.node_ids) - set(a.placeholder_ids), set(b.node_ids) - set(b.placeholder_ids)
        for n in sorted(got_a ^ got_b):
            over, under = over + (n in got_b), under + (n in got_a)
            if len(examples) < 20:
                examples.append({"user": u, "node": n, "class": "over" if n in got_b else "under"})
    return {"pairs": len(users) * len(node_ids), "over": over, "under": under, "examples": examples}
