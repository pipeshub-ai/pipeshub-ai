"""The projection worker: drains the change log in large batches, off the writers' critical path.

A writer's transaction only appends rows to ``kg.graph_changes`` (the capture triggers, kg_0004). This module projects them: a page of the oldest committed rows of an
org is re-projected from the current graph under the per-(org, app) locks and acknowledged by key (:func:`drain`), page after page until the log is empty. The work is
idempotent and keyed by node, so a node logged many times is projected once per page, a row logged while a page runs is simply drained by the next, and two drainers
never interleave on one connector (the same advisory lock the inline flush and the backfill take).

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
from app.core.org_context import OrgContext, bind
from app.services.graph_db.postgres.kg.locks import LOCK_CLASS
from app.services.graph_db.postgres.kg.model import CODE_EPOCH, COLL_CODE
from app.services.graph_db.postgres.kg.project import decode, grant_only, project
from app.services.graph_db.postgres.kg.writers import KgWriter

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.core.db import KernelDB, Tx

logger = logging.getLogger(__name__)
AHEAD = 5000                    # log rows past the page that are checked against what the page projected
PAGE = 25000                      # change-log keys per page: measured best (a page of 5,000 drained at less than half the rate of 25,000)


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


async def drain(db: KernelDB, org: str, *, limit: int = 25000) -> int:
    """Project and acknowledge the oldest change-log rows of finished transactions that no flush took (written by the query or indexing role, or left by a failed
    flush), up to ``limit`` node keys (the first row is always taken). Runs as the connectors service in an org unit; returns the number of keys taken.
    A ``RuntimeError`` from the projection leaves the rows where they are and propagates: the caller retries later."""
    async def go(tx: Tx) -> int:
        # One page of an org at a time across every process that drains (a second worker, a backfill): the lock is held to the end of the unit, so the page is projected and acknowledged
        # by one of them, and a caller that does not get it takes nothing (its rows are still in the log and it looks again).
        if not await tx.fetchval("/* pipeshub:kg.drain_lock */ SELECT pg_try_advisory_xact_lock($1::int, hashtext($2))", LOCK_CLASS, f"{org}|drain"):
            return 0
        rows = await tx.fetch(r"""/* pipeshub:kg.drain_read */ SELECT id, ends, grant_only FROM (
            SELECT id, ends, grant_only, sum(cardinality(ends)) OVER (ORDER BY txid, id) AS run FROM (
              SELECT id, txid, ends, grant_only FROM kg.graph_changes WHERE org_id = $1 AND txid <> pg_current_xact_id() AND NOT (ends @> ARRAY['3:@demote']::text[]) AND NOT EXISTS (SELECT 1 FROM unnest(ends) AS e WHERE e IS NULL OR e !~ '^[1-8]:[\s\S]+$' OR length(e) > 258) ORDER BY txid, id LIMIT 1000) q) r
            WHERE run - cardinality(ends) < $2 ORDER BY id""", org, limit)
        if not rows:
            return 0
        # The rows behind this page, as they are now: a row whose nodes this projection re-derives from the graph is satisfied by it (it was committed, with its graph change,
        # before the projection reads), so it is acknowledged with the page instead of projecting the same nodes again later. A group that appears pulls all its members in
        # (expansion), which in a bulk import is most of the log.
        ahead = await tx.fetch(r"""/* pipeshub:kg.drain_ahead */ SELECT id, ends, grant_only FROM kg.graph_changes WHERE org_id = $1 AND txid <> pg_current_xact_id() AND NOT (id = ANY($2::bigint[])) AND NOT (ends @> ARRAY['3:@demote']::text[]) AND NOT EXISTS (SELECT 1 FROM unnest(ends) AS e WHERE e IS NULL OR e !~ '^[1-8]:[\s\S]+$' OR length(e) > 258)
            ORDER BY id LIMIT $3""", org, [r["id"] for r in rows], AHEAD)
        st = await project(tx, org, decode(rows), grant_only=grant_only(rows))
        covered = {(COLL_CODE[k[0]], k[1]) for k in st.keys}
        # a node restamped alone satisfies a row of a grant change on it, never another change of it (that one restamps what is below the node, when its own page comes)
        deep = covered - {(COLL_CODE[k[0]], k[1]) for k in st.shallow}
        done = [r["id"] for r in rows] + [r["id"] for r in ahead if all(_code_key(e) in (covered if r["grant_only"] else deep) for e in r["ends"])]
        await KgWriter(tx).changes_delete(done)
        return sum(len(r["ends"]) for r in rows)
    return await db.run(go, write=True)


def _ctx(org: str) -> OrgContext:
    return OrgContext(org, None, "job", "job:kg-drain", "kg-drain")


async def drain_org(db: KernelDB, org: str, *, page: int = PAGE, max_rows: int | None = None, stop: asyncio.Event | None = None) -> DrainStats:
    """Page after page until the org's log has no committed row left (or ``max_rows`` were taken). ``stop``: checked before each page, never inside one (a page commits or rolls back
    whole, in a unit of its own), so a shutdown leaves what is not drained in the log for the next start."""
    st = DrainStats()
    t0 = time.perf_counter()
    with bind(_ctx(org)):
        while (max_rows is None or st.rows < max_rows) and not (stop is not None and stop.is_set()):
            n = await drain(db, org, limit=page)
            if not n:
                break
            st.rows += n
            st.pages += 1
    st.seconds = time.perf_counter() - t0
    platform_events.emit("knowledge_graph.changes.drained", stage="drain", count=st.rows)
    return st


async def lag_in(tx: Tx, org: str) -> int:
    """Committed change-log keys not yet projected for the org, in the caller's unit (rows the drain cannot read are counted by ``quarantined``, not here)."""
    return int(await tx.fetchval(r"/* pipeshub:kg.lag */ SELECT COALESCE(sum(cardinality(ends)), 0) FROM kg.graph_changes WHERE org_id = $1 AND NOT (ends @> ARRAY['3:@demote']::text[]) AND NOT EXISTS (SELECT 1 FROM unnest(ends) AS e WHERE e IS NULL OR e !~ '^[1-8]:[\s\S]+$' OR length(e) > 258)", org))


async def lag(db: KernelDB, org: str) -> int:
    """Committed change-log keys not yet projected for the org (rows the drain cannot read are counted by ``quarantined``, not here)."""
    with bind(_ctx(org)):
        async with db.uow() as tx:
            return await lag_in(tx, org)


async def quarantined(tx: Tx, org: str) -> list[int]:
    """Ids of the change-log rows the drain cannot read (kept in the log, out of every page)."""
    return [r["id"] for r in await tx.fetch(r"/* pipeshub:kg.poison */ SELECT id FROM kg.graph_changes WHERE org_id = $1 AND EXISTS (SELECT 1 FROM unnest(ends) AS e WHERE e IS NULL OR e !~ '^[1-8]:[\s\S]+$' OR length(e) > 258) ORDER BY id", org)]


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
    """May a reader trust kg for this connector? Its copy is verified (``shadow`` or ``enforce``), no row of the log is unreadable, and no change is waiting that can alter it: none logged
    for it or for the org as a whole (edges, principals), and none logged for another connector while either of the two links records across connectors (``cross_app``: a record's
    parent or group belongs to the other, so a change there reaches this one). A pending connector kg has never seen may link anything, so it is not current either. A node that changed
    connector is logged under both, so neither is current. A connector hidden whole by a restamp job (kind ``app``) is not current until the job is done. A ``rows`` job does not
    take the connector off: it marks every row whose stamp the change outdated, and every reader takes a marked row to the walk (``fence_job``, restamp.HIDDEN), so the rest of
    the connector is answered from stamps that are up to date."""
    return app_id in await current_apps(tx, org, [app_id])


# Everything :func:`current_apps` and :func:`serving_apps` ask, in one statement: per connector its state and whether a restamp job hides it whole, and for the org the
# principals' copy, whether a row of the log cannot be read, the connectors the log is waiting on, and which of those kg knows and which link across connectors. Read
# together they are one state of kg in any unit (five to seven statements read at read committed could each see another).
# ``pend`` seeks one connector after another in ``graph_changes_app``: a DISTINCT reads the whole log, which holds millions of rows behind a large import. It stops at '', which sorts
# first: a change of the whole org leaves no connector current (:func:`_current`), so neither the other names nor the unreadable rows, which take a read of every row, are asked for.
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
    CASE WHEN EXISTS (SELECT 1 FROM pend WHERE app_id = '') THEN false ELSE
        EXISTS (SELECT 1 FROM kg.graph_changes WHERE org_id = $1 AND EXISTS (SELECT 1 FROM unnest(ends) AS e WHERE e IS NULL OR e !~ '^[1-8]:[\s\S]+$' OR length(e) > 258)) END AS poison,
    ARRAY(SELECT app_id FROM pend) AS pending, ARRAY(SELECT id FROM seen) AS known, ARRAY(SELECT id FROM seen WHERE cross_app) AS linked, """ + EPOCH_SQL + " AS epoch"


async def _state(tx: Tx, org: str, app_ids: list[str]) -> tuple[dict[str, dict[str, Any]], Any]:
    row = await tx.fetchrow(STATE, org, sorted(set(app_ids)))
    if getattr(tx, "snapshot", False):
        tx.kg_epoch = row["epoch"]
    return {a["id"]: a for a in json.loads(row["apps"])}, row


def _current(apps: dict[str, dict[str, Any]], row: Any) -> set[str]:  # noqa: ANN401
    states = {a: x["cross"] for a, x in apps.items() if x["mode"] in ("shadow", "enforce") and not x["fenced"]}      # a restamp job of kind ``app`` hides the connector whole
    if not states or row["poison"]:                   # a row of the log that cannot be read may name anything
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
    apps, row = await _state(tx, org, app_ids)
    return {a for a in _current(apps, row) if apps[a]["mode"] == "enforce" and apps[a]["epoch"] == CODE_EPOCH and apps[a]["verified"] and not apps[a]["model_ignored"]
            and row["principals"] == "done"}


async def drain_or_retry(db: KernelDB, org: str, *, page: int = PAGE, stop: asyncio.Event | None = None) -> int:
    """One pass over an org that never raises: the rows taken, or 0 after a failure. A projection that gave up (``RuntimeError``) wrote nothing and leaves its rows in the log:
    it is counted and logged, and the next pass tries again. Any other error is counted as a failed pass and retried the same way."""
    try:
        return (await drain_org(db, org, page=page, stop=stop)).rows
    except RuntimeError:
        platform_events.emit("knowledge_graph.drain.deferred", stage="drain")
        logger.warning("kg drain gave up for an org (connectors it had not locked); the rows stay in the log, retrying later")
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
