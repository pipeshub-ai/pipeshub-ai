"""The projection worker: drains the change log in large batches, off the writers' critical path.

A writer's transaction only appends rows to ``kg.graph_changes`` (the capture triggers, kg_0004), each under the connector of the nodes it names. This module projects them: a page
of a connector's committed rows is re-projected from the current graph under that connector's lock and acknowledged by key (:func:`drain`), several connectors at a time, page after
page until the log is empty. The work is idempotent and keyed by node, so a node logged many times is projected once per page, a row logged while a page runs is simply drained by
the next, and two drainers never interleave on one connector (the same advisory lock the inline flush and the backfill take). The nodes whose rows span connectors (principals,
nodes that are gone) take the whole org's lock: they are projected apart, a few at a time.

A projection that gives up (``RuntimeError``: it kept reaching connectors it had not locked) writes nothing; the page stays in the log and the pass is retried later.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app import platform_events
from app.core.db import DbTimeout, LockTimeout, PoolTimeout
from app.core.org_context import OrgContext, bind
from app.services.graph_db.postgres.kg.locks import LOCK_CLASS
from app.services.graph_db.postgres.kg.model import (
    CODE_EPOCH,
    COLL_CODE,
    RECORD_COLLS,
    Key,
)
from app.services.graph_db.postgres.kg.project import decode, grant_only, project
from app.services.graph_db.postgres.kg.writers import KgWriter
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection

    from app.core.db import KernelDB, Tx

logger = logging.getLogger(__name__)
PAGE = 5000                       # node keys a unit of the drain projects: a few seconds under its connector's lock
WINDOW = 20_000                 # log rows (and nodes they name) a page is chosen from: a node written several times in a row is projected once and all its rows go together
WIDE_KEYS = 200                 # of the nodes whose rows span connectors (:func:`_spanning`): their unit holds the whole org, so it is kept to a moment
LANES = 4                       # connectors of an org drained at the same time, each under its own lock
LAG_CAP = 100_000               # log rows a count of what waits reads at most
OUTLASTED: dict[tuple[str, str], int] = {}      # (org, connector): its pages in a row with a statement that outlasted its budget, in this process; each halves the next page
OUTLASTED_MAX = 8               # and a connector with this many is copied again (``catchup``): its next page asks for the same thing
BEHIND: dict[str, set[str]] = {}      # per org the connectors ('': the rows of none) that are being copied again instead (``catchup``), in this process: their rows are left alone
COPYING = "copy"                 # the reason of the restamp job that says so to every process
FENCED = """/* pipeshub:kg.drain_copying */ SELECT EXISTS (SELECT 1 FROM kg.restamp_queue q LEFT JOIN kg.node_keys k ON k.org_id = q.org_id AND k.sk = q.app_sk
    WHERE q.org_id = $1 AND q.reason = $3 AND coalesce(k.id, '') = $2)"""


@dataclass
class DrainStats:
    rows: int = 0
    pages: int = 0
    seconds: float = 0.0

    @property
    def rows_per_s(self) -> float:
        return self.rows / self.seconds if self.seconds else 0.0


def _code_key(e: str) -> tuple[int, str]:
    code, _, nid = e.partition(":")
    return int(code), nid


# The connectors the org's log waits on ('' first: a change of no connector), one seek of ``graph_changes_app`` each.
WAITING = """/* pipeshub:kg.drain_apps */ WITH RECURSIVE seek AS ((SELECT app_id FROM kg.graph_changes WHERE org_id = $1 ORDER BY app_id LIMIT 1)
    UNION ALL SELECT (SELECT g.app_id FROM kg.graph_changes g WHERE g.org_id = $1 AND g.app_id > s.app_id ORDER BY g.app_id LIMIT 1) FROM seek s WHERE s.app_id IS NOT NULL)
    SELECT app_id FROM seek WHERE app_id IS NOT NULL"""
# The rows a page is chosen from: at most $3, naming at most about $3 nodes. In no asked order: the index on the connector returns them about as they were written, and an order
# would sort a log of millions of rows for each page.
READ = r"""/* pipeshub:kg.drain_read */ SELECT id, ends, grant_only FROM (SELECT id, ends, grant_only, sum(cardinality(ends)) OVER (ROWS UNBOUNDED PRECEDING) AS run FROM (
      SELECT id, ends, grant_only FROM kg.graph_changes WHERE org_id = $1 AND app_id = $2 AND txid <> pg_current_xact_id()
        AND NOT (ends @> ARRAY['3:@demote']::text[]) AND NOT EXISTS (SELECT 1 FROM unnest(ends) AS e WHERE e IS NULL OR e !~ '^[1-8]:[\s\S]+$' OR length(e) > 258) LIMIT $3) q) r
    WHERE run - cardinality(ends) < $3"""


async def _spanning(tx: Tx, org: str, keys: set[Key]) -> set[Key]:
    """The keys whose rows span connectors, so that their projection takes the org-wide lock (``project``): principals, nodes that are gone, and nodes of no connector."""
    colls, ids = zip(*sorted(k for k in keys if k[0] in RECORD_COLLS), strict=True) if any(k[0] in RECORD_COLLS for k in keys) else ((), ())
    placed = await tx.fetch("""/* pipeshub:kg.drain_placed */ SELECT n.coll, n.id FROM graph.nodes n JOIN unnest($2::text[], $3::text[]) AS k(c, i) ON n.coll = k.c AND n.id = k.i
        WHERE n.org_id = $1 AND (n.coll = 'apps' OR n.doc->>'connectorId' <> '')""", org, list(colls), list(ids)) if ids else []
    return keys - {(r["coll"], r["id"]) for r in placed}


def _first(rows: list, limit: int) -> int:
    """How many of ``rows`` name at most ``limit`` distinct keys (the first is always taken)."""
    seen: set[str] = set()
    for i, r in enumerate(rows):
        seen.update(r["ends"])
        if i and len(seen) > limit:
            return i
    return len(rows)


async def _mine(tx: Tx, org: str, app_id: str) -> bool:
    """Take the drain of a connector for this unit. False: another drainer has a page of it in flight."""
    return await tx.fetchval("/* pipeshub:kg.drain_lock */ SELECT pg_try_advisory_xact_lock($1::int, hashtext($2))", LOCK_CLASS, f"{org}|drain|{app_id}")


async def _take(tx: Tx, org: str, app_id: str, limit: int, page: list) -> list | None:
    """A page's rows into ``page`` and everything of them that stays inside its connectors projected: the rows that name nothing else are acknowledged, the others returned.
    None: another drainer has a page of this connector in flight, or a catch-up copies it again."""
    if not await _mine(tx, org, app_id) or await tx.fetchval(FENCED, org, app_id, COPYING):
        return None
    rows = await tx.fetch(READ, org, app_id, max(WINDOW, 4 * limit))
    n = _first(rows, limit)
    page[:], ahead = rows[:n], rows[n:]
    if not page:
        return []
    wide = await _spanning(tx, org, decode(page))
    named = {r["id"]: decode([r]) for r in page}
    inside = [r for r in page if not named[r["id"]] & wide]
    keys = decode(page) - wide
    if keys:
        st = await project(tx, org, keys, grant_only=grant_only(page) & keys)
        # The rows behind this page whose nodes this projection derived again from the graph: they were committed, with their graph change, before it read, so they go with the page.
        covered = {(COLL_CODE[k[0]], k[1]) for k in st.keys}
        # a node restamped alone satisfies a row of a grant change on it, never another change of it (that one restamps what is below the node, when its own page comes)
        deep = covered - {(COLL_CODE[k[0]], k[1]) for k in st.shallow}
        done = [r["id"] for r in inside] + [r["id"] for r in ahead if all(_code_key(e) in (covered if r["grant_only"] else deep) for e in r["ends"])]
        await KgWriter(tx).changes_delete(done)
    return [r for r in page if named[r["id"]] & wide]


async def _page(db: KernelDB, org: str, app_id: str, limit: int) -> int:
    """One page of a connector's rows ('': of no connector): what stays inside its connectors in one unit, then the nodes whose rows span the org, ``WIDE_KEYS`` at a time,
    each in a unit of its own, so that the org-wide lock is never held for a page. A row goes with the last of its nodes. Returns the keys taken."""
    page: list = []
    left = await db.run(lambda tx: _take(tx, org, app_id, limit, page), write=True)
    while left:
        part = left[:_first(left, WIDE_KEYS)]

        async def go(tx: Tx, part: list = part) -> bool:
            if not await _mine(tx, org, app_id):
                return False
            keys = await _spanning(tx, org, decode(part))
            if keys:
                await project(tx, org, keys, grant_only=grant_only(part) & keys)
            await KgWriter(tx).changes_delete([r["id"] for r in part])
            return True
        if not await db.run(go, write=True):
            break
        left = left[len(part):]
    return len({e for r in page for e in r["ends"]} - {e for r in left or () for e in r["ends"]})


async def drain(db: KernelDB, org: str, *, limit: int = PAGE, app_ids: Collection[str] | None = None) -> int:
    """Project and acknowledge a page of the change log of every connector it waits on (of ``app_ids``, given), up to ``limit`` node keys each (the first row is always taken) and
    ``LANES`` connectors at a time: the rows of finished transactions that no flush took. Runs as the connectors service in an org unit; returns the number of keys taken.
    A page that failed leaves its rows where they are and holds up no other connector's; the failure is raised once no page made progress (a ``RuntimeError`` from the
    projection and a lock held elsewhere among them): the caller retries later."""
    behind = BEHIND.get(org, ())
    waiting = [r["app_id"] for r in await db.run(lambda tx: tx.fetch(WAITING, org)) if (app_ids is None or r["app_id"] in app_ids) and r["app_id"] not in behind]
    gate = asyncio.Semaphore(LANES)

    async def lane(app_id: str) -> int:
        async with gate:
            try:
                n = await _page(db, org, app_id, max(1, limit >> OUTLASTED.get((org, app_id), 0)))
            except DbTimeout as e:
                if not isinstance(e, (LockTimeout, PoolTimeout)):      # a lock or a connection held elsewhere says nothing of the page
                    OUTLASTED[(org, app_id)] = OUTLASTED.get((org, app_id), 0) + 1
                raise
            OUTLASTED.pop((org, app_id), None)
            return n
    # The changes of no connector first and alone: their units wait for the whole org, and beside the others' pages they would wait for each of them.
    got = [*await asyncio.gather(*(lane(a) for a in waiting if not a), return_exceptions=True), *await asyncio.gather(*(lane(a) for a in waiting if a), return_exceptions=True)]
    failed = [x for x in got if isinstance(x, BaseException)]
    taken = sum(x for x in got if isinstance(x, int))
    if failed and not taken:
        raise failed[0]
    for x in failed:      # a projection that gave up (``RuntimeError``) is retried, as in :func:`drain_or_retry`
        level = logging.WARNING if isinstance(x, RuntimeError) else None
        error_class.log_failure(logger, "graph.provider.step_failed", x, include_error_text=False, level=level, op="kg_drain", step="page")
    return taken


def _ctx(org: str) -> OrgContext:
    return OrgContext(org, None, "job", "job:kg-drain", "kg-drain")


async def drain_org(db: KernelDB, org: str, *, page: int = PAGE, max_rows: int | None = None, stop: asyncio.Event | None = None, app_ids: Collection[str] | None = None,
                    seconds: float | None = None) -> DrainStats:
    """Page after page until the org's log (the rows of ``app_ids``, given) has no committed row left, ``max_rows`` were taken or ``seconds`` have passed. ``stop``: checked
    before each round of pages, never inside one (a page commits or rolls back whole, in units of its own), so a shutdown leaves what is not drained in the log for the next start."""
    st = DrainStats()
    t0 = time.perf_counter()
    more = {} if app_ids is None else {"app_ids": app_ids}
    with bind(_ctx(org)):
        while (max_rows is None or st.rows < max_rows) and (seconds is None or time.perf_counter() - t0 < seconds) and not (stop is not None and stop.is_set()):
            n = await drain(db, org, limit=page, **more)
            if not n:
                break
            st.rows += n
            st.pages += 1
    st.seconds = time.perf_counter() - t0
    platform_events.emit("knowledge_graph.changes.drained", stage="drain", count=st.rows)
    return st


async def lag_in(tx: Tx, org: str) -> int:
    """Committed change-log keys not yet projected for the org, in the caller's unit (rows the drain cannot read are counted by ``quarantined``, not here), of the first
    ``LAG_CAP`` rows: it is asked on every pass of the worker, and a log of millions of rows took each a minute."""
    return int(await tx.fetchval(r"/* pipeshub:kg.lag */ SELECT COALESCE(sum(cardinality(ends)), 0) FROM (SELECT ends FROM kg.graph_changes WHERE org_id = $1 ORDER BY id LIMIT $2) c WHERE NOT (ends @> ARRAY['3:@demote']::text[]) AND NOT EXISTS (SELECT 1 FROM unnest(ends) AS e WHERE e IS NULL OR e !~ '^[1-8]:[\s\S]+$' OR length(e) > 258)", org, LAG_CAP))


async def lag(db: KernelDB, org: str) -> int:
    """Committed change-log keys not yet projected for the org (rows the drain cannot read are counted by ``quarantined``, not here)."""
    with bind(_ctx(org)):
        async with db.uow() as tx:
            return await lag_in(tx, org)


async def quarantined(tx: Tx, org: str) -> list[int]:
    """Ids of the change-log rows the drain cannot read (kept in the log, out of every page), among its first ``LAG_CAP`` rows: they are never taken, so they come first in the end."""
    return [r["id"] for r in await tx.fetch(r"/* pipeshub:kg.poison */ SELECT id FROM (SELECT id, ends FROM kg.graph_changes WHERE org_id = $1 ORDER BY id LIMIT $2) c WHERE EXISTS (SELECT 1 FROM unnest(ends) AS e WHERE e IS NULL OR e !~ '^[1-8]:[\s\S]+$' OR length(e) > 258) ORDER BY id", org, LAG_CAP)]


async def purge_quarantined(db: KernelDB, org: str) -> int:
    """The operator's decision to drop unreadable rows (after looking at them): the nodes they named are repaired by a backfill."""
    async def go(tx: Tx) -> int:
        ids = await quarantined(tx, org)
        return await KgWriter(tx).changes_delete(ids) if ids else 0
    with bind(_ctx(org)):
        return await db.run(go, write=True)


async def fenced(tx: Tx, org: str, app_id: str) -> set[str]:
    """The kinds (``app``, ``rows``) of the restamp jobs queued for the connector that hide what they will restamp."""
    return {r["kind"] for r in await tx.fetch("""/* pipeshub:kg.app_fenced */ SELECT DISTINCT q.kind FROM kg.restamp_queue q JOIN kg.node_keys k ON k.org_id = q.org_id AND k.sk = q.app_sk
        WHERE q.org_id = $1 AND k.coll = 1 AND k.id = $2 AND q.fenced""", org, app_id)}


async def is_current(tx: Tx, org: str, app_id: str) -> bool:
    """May a reader trust kg for this connector? Its copy is verified (``shadow`` or ``enforce``), and no change is waiting that can alter it: none logged
    for it or for the org as a whole (principals, nodes of no connector), and none logged for another connector while either of the two links records across connectors (``cross_app``: a record's
    parent or group belongs to the other, so a change there reaches this one). A pending connector kg has never seen may link anything, so it is not current either. A node that changed
    connector is logged under both, so neither is current. A connector hidden whole by a restamp job (kind ``app``) is not current until the job is done. A ``rows`` job does not
    take the connector off: it marks every row whose stamp the change outdated, and every reader takes a marked row to the walk (``fence_job``, restamp.HIDDEN), so the rest of
    the connector is answered from stamps that are up to date."""
    return app_id in await current_apps(tx, org, [app_id])


# Everything :func:`current_apps` and :func:`serving_apps` ask, in one statement: per connector its state and whether a restamp job hides it whole, and for the org the
# principals' copy, the connectors the log is waiting on, and which of those kg knows and which link across connectors. Read
# together they are one state of kg in any unit (five to seven statements read at read committed could each see another).
# ``pend`` seeks one connector after another in ``graph_changes_app``: a DISTINCT reads the whole log, which holds millions of rows behind a large import. It stops at '', which sorts
# first: a change of the whole org leaves no connector current (:func:`_current`), so the other names are not asked for. A row the drain cannot read stays in the log under the
# connector it was written for, which is then never current: no read of the rows themselves is needed to know it.
# The org's kg write epoch (kg_0034): the sum of its write marks, the kg.counts rows under app_sk 0 and facet 0 (marks, not counts: no connector has key 0). Two snapshots that
# read the same sum saw the same committed writes to kg.records and kg.links. It is read here too, so that a check needs no statement of its own for it (``Tx.kg_epoch``).
EPOCH_SQL = "(SELECT coalesce(sum(m.n), 0)::bigint FROM kg.counts m WHERE m.org_id = $1 AND m.app_sk = 0 AND m.facet = 0)"
STATE = r"""/* pipeshub:kg.serving_state */ WITH RECURSIVE a AS MATERIALIZED (SELECT k.id, k.sk, s.mode, s.cross_app, s.code_epoch, s.verified_at FROM kg.projection_state s
        JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk WHERE s.org_id = $1 AND k.coll = 1 AND k.id = ANY($2::text[])),
    seek AS ((SELECT app_id FROM kg.graph_changes WHERE org_id = $1 ORDER BY app_id LIMIT 1)
        UNION ALL SELECT (SELECT g.app_id FROM kg.graph_changes g WHERE g.org_id = $1 AND g.app_id > s.app_id ORDER BY g.app_id LIMIT 1) FROM seek s WHERE s.app_id <> ''),
    pend AS MATERIALIZED (SELECT app_id FROM seek WHERE app_id IS NOT NULL),
    seen AS MATERIALIZED (SELECT k.id, s.cross_app FROM pend JOIN kg.node_keys k ON k.org_id = $1 AND k.coll = 1 AND k.id = pend.app_id
        JOIN kg.projection_state s ON s.org_id = k.org_id AND s.app_sk = k.sk)
SELECT (SELECT coalesce(json_agg(json_build_object('id', a.id, 'mode', a.mode, 'cross', a.cross_app, 'epoch', a.code_epoch, 'verified', a.verified_at IS NOT NULL,
            'model_ignored', EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'apps' AND n.id = a.id
                AND n.doc->>'permissionModel' = 'APP_LEVEL' AND n.doc->>'accessLimit' = 'CREATOR'),
            'fenced', EXISTS (SELECT 1 FROM kg.restamp_queue q WHERE q.org_id = $1 AND q.app_sk = a.sk AND q.kind = 'app' AND q.fenced))), '[]')::text FROM a) AS apps,
    (SELECT p.backfill_cursor FROM kg.projection_state p WHERE p.org_id = $1 AND p.app_sk = 0) AS principals,
    ARRAY(SELECT app_id FROM pend) AS pending, ARRAY(SELECT id FROM seen) AS known, ARRAY(SELECT id FROM seen WHERE cross_app) AS linked, """ + EPOCH_SQL + " AS epoch"


async def _state(tx: Tx, org: str, app_ids: list[str]) -> tuple[dict[str, dict[str, Any]], Any]:
    row = await tx.fetchrow(STATE, org, sorted(set(app_ids)))
    if getattr(tx, "snapshot", False):
        tx.kg_epoch = row["epoch"]
    return {a["id"]: a for a in json.loads(row["apps"])}, row


def _current(apps: dict[str, dict[str, Any]], row: Any) -> set[str]:  # noqa: ANN401
    states = {a: x["cross"] for a, x in apps.items() if x["mode"] in ("shadow", "enforce") and not x["fenced"]}      # a restamp job of kind ``app`` hides the connector whole
    if not states:
        return set()
    pending = list(row["pending"])
    if "" in pending:
        return set()
    states = {a: x for a, x in states.items() if a not in pending}
    if not pending or not states:
        return set(states)
    if set(row["linked"]) or not set(row["known"]) >= set(pending):
        return set()
    return {a for a, cross in states.items() if not cross}


async def current_apps(tx: Tx, org: str, app_ids: list[str]) -> set[str]:
    """Of ``app_ids``, the connectors :func:`is_current` holds current, read once for all of them (:data:`STATE`)."""
    return _current(*await _state(tx, org, app_ids))


async def serves(tx: Tx, org: str, app_id: str) -> bool:
    """May a reader answer from kg for this connector? The stricter question, for the readers: :func:`is_current`, and the connector is in ``enforce`` (``shadow`` only compares), it was
    verified by this code (``code_epoch`` is the code's, ``verified_at`` is set), and the org's principals are copied (their pseudo-connector, ``app_sk`` 0, has finished its copy:
    the closure of every user is part of every answer). Not one limited to its creator with ``APP_LEVEL`` still stored: its stamps may have been compiled as an app that
    opens everything, which readers no longer take it for (``app_opens``). Anything else is the walk."""
    return app_id in await serving_apps(tx, org, [app_id])


async def serving_apps(tx: Tx, org: str, app_ids: list[str]) -> set[str]:
    """Of ``app_ids``, the connectors :func:`serves` holds, read once for all of them (:func:`current_apps`, then their states in one statement). In a snapshot unit
    (``Tx.snapshot``) each connector's answer is read once and kept on the unit: a page asks it of every reader it runs, and inside one snapshot it cannot change.
    A unit that reads at each statement (read committed) asks every time."""
    memo = tx.kg_served if getattr(tx, "snapshot", False) else None
    ask = sorted(set(app_ids) if memo is None else set(app_ids) - set(memo))
    got = await _serving(tx, org, ask) if ask else set()
    if memo is None:
        return got
    memo.update({a: a in got for a in ask})
    return {a for a in app_ids if memo[a]}


async def _serving(tx: Tx, org: str, app_ids: list[str]) -> set[str]:
    return _served(*await _state(tx, org, app_ids))


async def only_waits(tx: Tx, org: str, app_id: str) -> bool:
    """Whether changes of its own that wait in the log are all that keeps a connector from being served (:func:`serves`), as in a sync: what kg holds of a node is then what the
    graph gives it, but of the nodes those changes name and of what depends on them. Never of a connector whose records hang under another's (``cross_app``)."""
    apps, row = await _state(tx, org, [app_id])
    return (app_id in row["pending"] and app_id in apps and not apps[app_id]["cross"]
            and app_id in _served(apps, {**row, "pending": [a for a in row["pending"] if a != app_id]}))


def _served(apps: dict[str, dict[str, Any]], row: Any) -> set[str]:  # noqa: ANN401
    return {a for a in _current(apps, row) if apps[a]["mode"] == "enforce" and apps[a]["epoch"] == CODE_EPOCH and apps[a]["verified"] and not apps[a]["model_ignored"]
            and row["principals"] == "done"}


async def drain_or_retry(db: KernelDB, org: str, *, page: int = PAGE, stop: asyncio.Event | None = None, seconds: float | None = None) -> int:
    """One pass over an org that never raises: the rows taken, or 0 after a failure. A projection that gave up (``RuntimeError``) wrote nothing and leaves its rows in the log:
    it is counted and logged, and the next pass tries again. Any other error is counted as a failed pass and retried the same way."""
    try:
        return (await drain_org(db, org, page=page, stop=stop, seconds=seconds)).rows
    except RuntimeError:
        platform_events.emit("knowledge_graph.drain.deferred", stage="drain")
        logger.warning("kg drain gave up for an org (connectors it had not locked); the rows stay in the log, retrying later")
    except LockTimeout:
        platform_events.emit("knowledge_graph.drain.deferred", stage="drain")
        logger.info("kg drain waits for a lock held elsewhere; the rows stay in the log, retrying later")
    except Exception:
        platform_events.emit("knowledge_graph.drain.failed", stage="drain")
        logger.exception("kg drain failed for an org; retrying")
    return 0


async def run(db: KernelDB, orgs: Callable[[], Awaitable[list[str]]], *, page: int = PAGE, idle_s: float = 0.5, stop: asyncio.Event | None = None) -> None:
    """Drain every org ``orgs()`` names, forever (until ``stop`` is set): a pass per org, then a pause when nothing was left or the pass failed."""
    stop = stop or asyncio.Event()
    while not stop.is_set():
        took = 0
        for org in await orgs():
            if stop.is_set():
                break
            took += await drain_or_retry(db, org, page=page, stop=stop)
        if not took:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), idle_s)
