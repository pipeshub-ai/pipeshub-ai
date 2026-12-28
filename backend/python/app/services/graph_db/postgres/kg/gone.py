"""What kg still keeps of nodes and connectors once they are gone from the graph: a phase of the kg worker (kg_0033).

The projection removes a gone node's rows (``project``: records, scopes, links, grants, closure) but never its surrogate key, and a gone connector keeps its projection
state, its classes and their anchors, and its counter rows. :func:`run` removes them for an org, in two parts:

- :func:`purge_apps`: a connector whose node is gone, with no change of it left in the log and no kg row naming its key except its own state, classes and counters, loses
  those and its key, in one unit.
- :func:`sweep`: the org's node keys in pages of ``PAGE`` (a cursor kept in memory; a restart begins again), dropping the key of every node that the graph no longer holds
  and that no kg row names. After a connector is purged the sweep runs every pass until it has been over every key once; otherwise a page that drops nothing is
  followed by the next only ``IDLE_S`` later, so a steady org costs one page a minute. The keys of a full page also bound a second look (the last page's has no end: a row
  may lie above every key), for record rows of no connector whose node the graph no longer holds and that nothing else names (:data:`LEFT_OVER`): a depth
  recompute of an earlier release could write one back after the node was deleted, and every other check looks by connector. Such a row goes here, its key with
  the next round.

Why dropping such a key is safe: kg joins on keys, and every row that could name one is checked in the same statement (the key itself, a parent, a group or a connector
of a record, a link's end, a grant's principal or node, a closure's user or principal, an access list, a class's group or anchor). The stamps' ``path`` and a grant's
placement marks (``node_parent``, ``node_group``) are derived from those same record columns of the grant's node, and the projection rewrites a mark in the unit that
changes the column it reads (``grant_marks.refresh``; an unfilled mark is NULL), so they name no key the check does not; those two columns have no index, so checking
them here would read every grant of the org per page. Keys come from a sequence and are never given out twice, so a
row left stale somewhere cannot come to name another node; and a node that comes back gets a new key, with nothing in kg holding the old one. Both parts hold the org's
kg lock exclusively (every unit that reads or writes keys holds it shared: ``locks``), so no projection reads a key between the check and the delete. They take it
without waiting and skip the org when it is held.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING

from app.core.org_context import bind
from app.services.graph_db.postgres.kg.drainer import _ctx
from app.services.graph_db.postgres.kg.locks import LOCK_CLASS, try_lock_apps
from app.services.graph_db.postgres.kg.model import CODE_COLL, COLL_CODE
from app.services.graph_db.postgres.kg.writers import KgWriter

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Iterable

    from app.core.db import KernelDB, Tx

PAGE = 5000               # keys one unit of the sweep checks
PAGES_PER_PASS = 4        # units one pass of the worker runs for an org
IDLE_S = 60.0             # the wait before the next page once a page dropped nothing
APPS_PER_PASS = 20        # gone connectors one pass purges
APP = COLL_CODE["apps"]
END = 2**63 - 1           # the last page's upper bound: no key of a record row is above it
COLLS = [CODE_COLL[c] for c in range(1, max(CODE_COLL) + 1)]        # the graph collection of each key's coll code ($n[coll])

# Every kg row that can name a key, for the key ``{k}``: the rows other than its own record, then with it.
_NAMED_ELSEWHERE = """(EXISTS (SELECT 1 FROM kg.records r WHERE r.org_id = $1 AND r.parent_sk = {k})
    OR EXISTS (SELECT 1 FROM kg.records r WHERE r.org_id = $1 AND r.group_sk = {k})
    OR EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk = {k}) OR EXISTS (SELECT 1 FROM kg.links l WHERE l.org_id = $1 AND l.child_sk = {k})
    OR EXISTS (SELECT 1 FROM kg.scope_members m WHERE m.org_id = $1 AND m.principal_sk = {k})
    OR EXISTS (SELECT 1 FROM kg.scope_members m WHERE m.org_id = $1 AND m.node_sk = {k})
    OR EXISTS (SELECT 1 FROM kg.principal_closure c WHERE c.org_id = $1 AND c.user_sk = {k})
    OR EXISTS (SELECT 1 FROM kg.principal_closure c WHERE c.org_id = $1 AND c.principal_sk = {k})
    OR EXISTS (SELECT 1 FROM kg.scopes s WHERE s.org_id = $1 AND s.sk = {k}) OR EXISTS (SELECT 1 FROM kg.scope_classes c WHERE c.org_id = $1 AND c.group_sk = {k}))"""
_NAMED = f"(EXISTS (SELECT 1 FROM kg.records r WHERE r.org_id = $1 AND r.sk = {{k}}) OR {_NAMED_ELSEWHERE})"
# The next page of keys after $2, and whether each is free: a node (not a connector: purge_apps) the graph no longer holds and no row names.
PAGE_FREE = f"""/* pipeshub:kg.gone_page */ WITH p AS MATERIALIZED (SELECT k.coll, k.id, k.sk FROM kg.node_keys k WHERE k.org_id = $1 AND k.sk > $2 ORDER BY k.sk LIMIT $3)
SELECT p.coll, p.id, p.sk, (p.coll <> {APP} AND NOT EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = ($4::text[])[p.coll] AND n.id = p.id)
    AND NOT EXISTS (SELECT 1 FROM kg.class_literals a WHERE a.org_id = $1 AND a.anchor_sk = p.sk) AND NOT {_NAMED.format(k="p.sk")}) AS free
  FROM p ORDER BY p.sk"""
# The first $5 record rows of no connector in the page's range of keys (after $2, up to $3), a range of records_app, whose node ($4[coll]) the graph no longer holds
# and that nothing else names. One that a row still names is left: the change that removed its node is waiting in the log, and its projection needs the row to find what hung below it.
LEFT_OVER = f"""/* pipeshub:kg.gone_left_over */ SELECT k.sk FROM kg.records k WHERE k.org_id = $1 AND k.app_sk IS NULL AND k.sk > $2 AND k.sk <= $3 AND k.coll IN (2, 3)
    AND NOT EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = ($4::text[])[k.coll] AND n.id = k.id) AND NOT {_NAMED_ELSEWHERE.format(k="k.sk")}
  ORDER BY k.sk LIMIT $5"""
# The connectors whose node is gone, with nothing of theirs left to project, and whose key no row names except their own state, classes (and the anchors of those
# classes) and counters. The gone ones are found first (one key read each), so an org whose connectors all exist reads nothing more.
GONE_APPS = f"""/* pipeshub:kg.gone_apps */ WITH g AS MATERIALIZED (SELECT k.id, k.sk FROM kg.node_keys k WHERE k.org_id = $1 AND k.coll = {APP}
      AND NOT EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = k.id))
SELECT g.id, g.sk FROM g WHERE NOT EXISTS (SELECT 1 FROM kg.graph_changes c WHERE c.org_id = $1 AND c.app_id = g.id)
    AND NOT EXISTS (SELECT 1 FROM kg.records r WHERE r.org_id = $1 AND r.app_sk = g.sk) AND NOT EXISTS (SELECT 1 FROM kg.scopes s WHERE s.org_id = $1 AND s.app_sk = g.sk)
    AND NOT EXISTS (SELECT 1 FROM kg.scope_members m WHERE m.org_id = $1 AND m.app_sk = g.sk)
    AND NOT EXISTS (SELECT 1 FROM kg.principal_closure c WHERE c.org_id = $1 AND c.app_sk = g.sk)
    AND NOT EXISTS (SELECT 1 FROM kg.restamp_queue q WHERE q.org_id = $1 AND q.app_sk = g.sk)
    AND NOT EXISTS (SELECT 1 FROM kg.class_literals a WHERE a.org_id = $1 AND a.anchor_sk = g.sk
      AND NOT EXISTS (SELECT 1 FROM kg.scope_classes c WHERE c.org_id = $1 AND c.id = a.class_id AND c.app_sk = g.sk))
    AND NOT {_NAMED.format(k="g.sk")}
  ORDER BY g.sk LIMIT $2"""
CLASSES = "/* pipeshub:kg.gone_classes */ SELECT id FROM kg.scope_classes WHERE org_id = $1 AND app_sk = $2"
# shortcut: class_literals has no index by class, so this reads the org's anchors once per gone connector; an index (org_id, class_id) if that grows slow
LITERALS = "/* pipeshub:kg.gone_literals */ SELECT anchor_sk, class_id FROM kg.class_literals WHERE org_id = $1 AND class_id = ANY($2::bigint[])"
COUNTS = "/* pipeshub:kg.gone_counts */ SELECT id FROM kg.counts WHERE org_id = $1 AND app_sk = $2"

_cursor: dict[str, int] = {}          # per org: the last key swept
_due: dict[str, float] = {}           # per org: when the next page is due (monotonic seconds)
_fast: set[str] = set()               # orgs whose sweep runs every pass until it ends (a connector of theirs was just purged)
_held: set[str] = set()               # orgs whose last sweep page found the org held by another unit: they try again at the poll


def retain(orgs: Iterable[str]) -> None:
    """Forget the sweep state of the orgs no longer served: no pass visits them again, and a ``_fast`` left behind would keep the worker from resting."""
    keep = set(orgs)
    for org in _fast - keep:
        _fast.discard(org)
    _held.intersection_update(keep)
    for state in (_cursor, _due):
        for org in [o for o in state if o not in keep]:
            del state[org]


def sweeping() -> bool:
    """A sweep after a purge is under way: it runs every pass until it ends, and its pages may drop nothing. One whose org another unit
    holds is not: it cannot run until that unit ends, so it waits for the poll (``held``) instead of making every pass."""
    return bool(_fast - _held)


def held() -> bool:
    """A sweep after a purge is owed but its org was held by another unit at its last try."""
    return bool(_fast & _held)


async def _locked(tx: Tx, org: str, *, counts: bool) -> bool:
    if not await try_lock_apps(tx, org, set(), org_wide=True):
        return False
    # the counter fold rewrites a connector's counter rows under a lock of its own (kg.counts)
    return not counts or await tx.fetchval("/* pipeshub:kg.counts_lock */ SELECT pg_try_advisory_xact_lock($1::int, hashtext($2))", LOCK_CLASS, f"{org}|counts")


async def purge_apps(db: KernelDB, org: str) -> int:
    """Remove what kg keeps of the org's gone connectors (at most ``APPS_PER_PASS``), in one unit: the connectors purged (0 also when another unit holds the org)."""
    async def go(tx: Tx) -> int:
        apps = await tx.fetch(GONE_APPS, org, APPS_PER_PASS)
        if not apps or not await _locked(tx, org, counts=True):
            return 0
        apps = await tx.fetch(GONE_APPS, org, APPS_PER_PASS)        # again, under the lock: a projection may have written since
        w = KgWriter(tx)
        for a in apps:
            classes = [r["id"] for r in await tx.fetch(CLASSES, org, a["sk"])]
            if classes:
                await w.class_literals_delete([(r["anchor_sk"], r["class_id"]) for r in await tx.fetch(LITERALS, org, classes)])
                await w.classes_delete(classes)
            if counts := [r["id"] for r in await tx.fetch(COUNTS, org, a["sk"])]:
                await w.counts_delete(counts)
            await w.projection_delete(a["sk"])
            await w.node_keys_delete([(APP, a["id"])])
        return len(apps)
    return await db.run(go, write=True)


async def sweep(db: KernelDB, org: str) -> tuple[int, bool] | None:
    """One page of the sweep in one unit: (keys and left-over record rows dropped, whether the page was full), or None when another unit holds the org."""
    after = _cursor.get(org, 0)

    async def go(tx: Tx) -> tuple[list, int] | None:
        if not await _locked(tx, org, counts=False):
            return None
        rows = await tx.fetch(PAGE_FREE, org, after, PAGE, COLLS)
        free = [(r["coll"], r["id"]) for r in rows if r["free"]]
        if free:
            await KgWriter(tx).node_keys_delete(free)
        # A record row's key need not be in node_keys, so only a full page ends at its last key. Every writer of kg.records holds the org's lock shared
        # (``locks.lock_apps``) until it commits: a row read here is not one whose node is still being written.
        last = rows[-1]["sk"] if len(rows) == PAGE else END
        left = [r["sk"] for r in await tx.fetch(LEFT_OVER, org, after, last, COLLS, PAGE)]
        if left:
            await KgWriter(tx).records_delete(left)
        return rows, len(free) + len(left)
    got = await db.run(go, write=True)
    if got is None:
        return None
    rows, n = got
    full = len(rows) == PAGE
    if full:
        _cursor[org] = rows[-1]["sk"]         # only once the unit committed
    else:
        _cursor.pop(org, None)                # the end of the keys: the next page starts again
    return n, full


async def run(db: KernelDB, org: str, *, stop: asyncio.Event | None = None) -> int:
    """One pass over an org: purge its gone connectors, then up to ``PAGES_PER_PASS`` pages of the sweep when one is due. The connectors purged plus the keys dropped."""
    with bind(_ctx(org)):
        done = await purge_apps(db, org)
        if done:                              # a connector just went: the keys of its nodes are free now, anywhere in the key range
            _fast.add(org)
            _cursor.pop(org, None)
        for _ in range(PAGES_PER_PASS):
            if (stop is not None and stop.is_set()) or (org not in _fast and time.monotonic() < _due.get(org, 0.0)):
                break
            got = await sweep(db, org)
            if got is None:
                _held.add(org)
                break
            _held.discard(org)
            n, full = got
            done += n
            if not full:                      # every key seen once
                _fast.discard(org)
                _due[org] = time.monotonic() + IDLE_S
                break
            if not n and org not in _fast:
                _due[org] = time.monotonic() + IDLE_S
    return done
