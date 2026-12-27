"""A copy whose changes are past replaying is made again, in place.

The change log holds a row for every write of a node and of each of its edges, so a large import logs a record several times over, and the drain derives it again in every page that
names it, with everything the change reaches. Past ``REPLAY_MAX`` rows waiting for one connector that costs more than deriving each of its nodes once from the graph as it is. So the
connector is copied again over the rows it has (:func:`copy_again`), a page of nodes per unit under its lock as a backfill's batch does; the rows whose node is gone go; and only
then the log rows committed before the start are dropped (every node was read after them).

Nothing is taken from a reader by it: the connector was not current while its rows waited (``drainer.is_current``), the rows wait until its copy is finished, and the listing goes on
reading the rows kg holds, now nearer to the graph. It ends as any finished copy: not verified, which the connector's next turn stamps, verifies and promotes (:mod:`bootstrap`).
A connector that links records across connectors may have changed what the others that do hold: its rows are what keeps them off the copy too, so they are all copied again with it.
The rows of no connector ('') may name anything: past the limit every connector and the org's principals are copied again.

shortcut: a catch-up that is cut (a restart) starts again from its first page, the log being as it was; keep its cursor in the database if a copy comes to outlast the time between two restarts.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import TYPE_CHECKING

from app import platform_events
from app.core.db import DbTimeout
from app.core.org_context import OrgContext, bind
from app.services.graph_db.postgres.kg import bootstrap, drainer
from app.services.graph_db.postgres.kg.backfill import INEXACT, principal_page
from app.services.graph_db.postgres.kg.locks import lock_apps
from app.services.graph_db.postgres.kg.model import (
    CODE_COLL,
    CODE_EPOCH,
    Key,
)
from app.services.graph_db.postgres.kg.project import project
from app.services.graph_db.postgres.kg.reader import load_sks
from app.services.graph_db.postgres.kg.verify import GHOSTS, app_nodes
from app.services.graph_db.postgres.kg.writers import CAP, KgWriter
from app.utils import error_class

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from typing import TypeVar

    from app.core.db import KernelDB, Tx

    T = TypeVar("T")

logger = logging.getLogger(__name__)
REPLAY_MAX = 1_000_000          # log rows waiting for one connector (or for none) that are still replayed
CHECK_S = 60.0                  # how often the worker looks for a log past replaying
PAGE = 1000                     # nodes per unit, as a copy batch
WIDE = 200                      # nodes per unit that holds the whole org: those that are gone, and the principals
SCAN = 5_000                    # nodes one statement looks at for those of no connector (no index the role may use finds them)
LANES = 4                       # connectors copied at the same time, each under its own lock
WAIT_S = 2.0                    # a page that met a lock held elsewhere, or a database too busy to answer in time, is tried again after about this long,
TRIES = 100                     # at most this many times in a row: a copy of a large connector is hours of work

MANY = "/* pipeshub:kg.catchup_many */ SELECT EXISTS (SELECT 1 FROM kg.graph_changes WHERE org_id = $1 AND app_id = $2 OFFSET $3 LIMIT 1)"
# What a transaction this snapshot sees changed is in every graph read made from now on, so its rows are covered by a copy that starts now.
UPTO = "/* pipeshub:kg.catchup_upto */ SELECT pg_current_snapshot()::text"
# The connectors kg has a copy of, whole or begun: one never begun reads the graph after the rows it is dropped of.
COPIES = """/* pipeshub:kg.catchup_copies */ SELECT k.id, s.app_sk FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk AND k.coll = 1
    WHERE s.org_id = $1 AND s.backfill_cursor IS NOT NULL"""
# The connectors that hold records under another's, or other connectors' records under theirs.
LINKED = """/* pipeshub:kg.catchup_linked */ SELECT k.id FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.sk = s.app_sk AND k.coll = 1
    WHERE s.org_id = $1 AND s.cross_app"""
JOBS = "/* pipeshub:kg.catchup_jobs */ SELECT id FROM kg.restamp_queue WHERE org_id = $1 AND app_sk = $2 ORDER BY id"
MARKED = "/* pipeshub:kg.catchup_marked */ SELECT sk, coll, id, kind FROM kg.records WHERE org_id = $1 AND fence_job = $2 ORDER BY sk LIMIT $3"
# Principals kg keeps a key of and the graph no node.
GONE_PRINCIPALS = """/* pipeshub:kg.catchup_gone */ SELECT k.coll, k.id FROM kg.node_keys k WHERE k.org_id = $1 AND k.coll > 3 AND (k.coll, k.id) > ($2::smallint, $3)
    AND NOT EXISTS (SELECT 1 FROM graph.nodes n WHERE n.org_id = k.org_id AND n.coll = ($4::text[])[k.coll] AND n.id = k.id) ORDER BY k.coll, k.id LIMIT $5"""
# Nodes of no connector: the rows kg holds under none, and the graph's records and groups that name none (``last``: where the next page goes on, None at the end).
APPLESS = """/* pipeshub:kg.catchup_appless */ SELECT r.sk AS at, ($3::text[])[r.coll] AS coll, r.id FROM kg.records r WHERE r.org_id = $1 AND r.app_sk IS NULL AND r.sk > $2 ORDER BY r.sk LIMIT $4"""
APPLESS_NODES = """/* pipeshub:kg.catchup_appless_nodes */ SELECT max(n.id) AS last, array_agg(n.id) FILTER (WHERE coalesce(n.doc->>'connectorId', '') = '') AS ids
    FROM (SELECT n.id, n.doc FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = $2 AND n.id > $3 ORDER BY n.id LIMIT $4) n"""
# A request to take a connector off the readers (``net.MARKER``) is no change: it stays for the worker that acts on it. A row that cannot be read stays for the
# operator (``drainer.quarantined``), as the drain leaves it.
COVERED = r"""/* pipeshub:kg.catchup_covered */ SELECT id, pg_visible_in_snapshot(txid, $3::text::pg_snapshot) AND app_id = ANY($4::text[]) AND NOT (ends @> ARRAY['3:@demote']::text[])
      AND NOT EXISTS (SELECT 1 FROM unnest(ends) AS e WHERE e IS NULL OR e !~ '^[1-8]:[\s\S]+$' OR length(e) > 258) AS covered
    FROM kg.graph_changes WHERE org_id = $1 AND id > $2 ORDER BY id LIMIT $5"""


def _ctx(org: str) -> OrgContext:
    return OrgContext(org, None, "job", "job:kg-catchup", "kg-catchup")


async def _unit(db: KernelDB, go: Callable[[Tx], Awaitable[T]], stop: asyncio.Event | None) -> T:
    """``go`` in a write unit of its own, again when it times out (each unit is idempotent and a failed one wrote nothing)."""
    for n in range(TRIES):
        try:
            return await db.run(go, write=True)
        except DbTimeout:
            if n == TRIES - 1 or (stop is not None and stop.is_set()):
                raise
            await asyncio.sleep(WAIT_S * random.uniform(0.5, 1.5))
    raise AssertionError("unreachable")


async def due(db: KernelDB, org: str) -> set[str]:
    """The connectors whose waiting rows are past replaying, by their number or because page after page of them outlasts its budget; '' for the rows of no connector."""
    async def go(tx: Tx) -> set[str]:
        waiting = [r["app_id"] for r in await tx.fetch(drainer.WAITING, org)]
        return {a for a in waiting if drainer.OUTLASTED.get((org, a), 0) >= drainer.OUTLASTED_MAX or await tx.fetchval(MANY, org, a, REPLAY_MAX)}
    with bind(_ctx(org)):
        return await db.run(go)


async def _derive(db: KernelDB, org: str, keys: set[Key], stop: asyncio.Event | None) -> None:
    """Derive nodes that no connector's pages hold (gone, moved, of no connector): their units hold the whole org, so they are small."""
    ks = sorted(keys)
    for i in range(0, len(ks), WIDE):
        async def go(tx: Tx, part: set[Key] = set(ks[i:i + WIDE])) -> None:  # noqa: B006
            await project(tx, org, part, lock_for={""}, expand_neighbours=False, stamps=False)
        await _unit(db, go, stop)


async def copy_again(db: KernelDB, org: str, app_id: str, *, page: int = PAGE, stop: asyncio.Event | None = None) -> bool:
    """Derive every node of a connector again over the rows kg holds, drop the rows no node of it accounts for, and leave a finished copy to be stamped and verified. True when
    done, False when ``stop`` ended it. The restamp jobs that waited for the connector go: their rows are stamped with the rest of it."""
    after: Key | None = None
    inexact = False
    with bind(_ctx(org)):
        app_sk = (await db.run(lambda tx: load_sks(tx, org, {("apps", app_id)}))).get(("apps", app_id))
        if app_sk is None:
            return True
        while True:
            if stop is not None and stop.is_set():
                return False

            async def batch(tx: Tx, after: Key | None = after) -> tuple[Key | None, bool]:
                nodes = await app_nodes(tx, org, app_id, after, page)
                if not nodes:
                    return None, False
                st = await project(tx, org, set(nodes), lock_for={app_id}, expand_neighbours=False, stamps=False)
                return nodes[-1], app_sk in st.off
            after, off = await _unit(db, batch, stop)
            inexact |= off
            if after is None:
                break
        at = 0
        while rows := await db.run(lambda tx, at=at: tx.fetch(GHOSTS, org, app_sk, at, CAP, app_id)):
            if stop is not None and stop.is_set():
                return False
            await _derive(db, org, {(CODE_COLL[r["coll"]], r["id"]) for r in rows if r["ghost"]}, stop)
            at = rows[-1]["sk"]

        async def finish(tx: Tx) -> list[int]:
            await lock_apps(tx, org, {app_id}, org_wide=False)
            await KgWriter(tx).projection_set(app_sk, epoch=0 if inexact else CODE_EPOCH, mode="legacy", digest=INEXACT if inexact else None, cursor="done", verified_at=None)
            return [r["id"] for r in await tx.fetch(JOBS, org, app_sk)]
        jobs = await _unit(db, finish, stop)
        bootstrap.copied_again(org, app_id)
        for job in jobs:
            async def lift(tx: Tx, job: int = job) -> bool:
                await lock_apps(tx, org, {app_id}, org_wide=False)
                rows = await tx.fetch(MARKED, org, job, CAP)
                if rows:
                    await KgWriter(tx).fence_rows([(r["sk"], r["coll"], r["id"], r["kind"]) for r in rows], None)
                    return True
                await KgWriter(tx).queue_done(job)
                return False
            while await _unit(db, lift, stop):
                if stop is not None and stop.is_set():
                    return False
    return True


async def principals_again(db: KernelDB, org: str, *, stop: asyncio.Event | None = None) -> bool:
    """The closure of every principal again (their grants are rows of the nodes they are on), what kg keeps of principals that are gone, and the nodes of no connector. True when done."""
    with bind(_ctx(org)):
        after: Key | None = None
        while True:
            if stop is not None and stop.is_set():
                return False

            async def batch(tx: Tx, after: Key | None = after) -> Key | None:
                nodes = await principal_page(tx, org, after, WIDE)
                if nodes:
                    await project(tx, org, set(nodes), expand_neighbours=False, stamps=False, grant_only=frozenset(nodes))
                return nodes[-1] if nodes else None
            if (after := await _unit(db, batch, stop)) is None:
                break
        names = [CODE_COLL[c] for c in range(1, max(CODE_COLL) + 1)]
        at: tuple = (0, "")
        while rows := await db.run(lambda tx, at=at: tx.fetch(GONE_PRINCIPALS, org, *at, names, WIDE)):
            await _derive(db, org, {(CODE_COLL[r["coll"]], r["id"]) for r in rows}, stop)
            at = (rows[-1]["coll"], rows[-1]["id"])
        sk = 0
        while rows := await db.run(lambda tx, sk=sk: tx.fetch(APPLESS, org, sk, names, CAP)):
            await _derive(db, org, {(r["coll"], r["id"]) for r in rows}, stop)
            sk = rows[-1]["at"]
        for coll in ("recordGroups", "records"):
            last = ""
            while (r := await db.run(lambda tx, coll=coll, last=last: tx.fetchrow(APPLESS_NODES, org, coll, last, SCAN)))["last"] is not None:
                if stop is not None and stop.is_set():
                    return False
                await _derive(db, org, {(coll, i) for i in r["ids"] or ()}, stop)
                last = r["last"]
    return True


async def drop(db: KernelDB, org: str, scopes: set[str], upto: str, *, stop: asyncio.Event | None = None) -> int:
    """Take the rows of ``scopes`` that ``upto`` (:data:`UPTO`) sees off the log; returns how many."""
    at = n = 0
    with bind(_ctx(org)):
        while rows := await db.run(lambda tx, at=at: tx.fetch(COVERED, org, at, upto, sorted(scopes), 4 * CAP)):
            if stop is not None and stop.is_set():
                break
            if ids := [r["id"] for r in rows if r["covered"]]:
                n += await _unit(db, lambda tx, ids=ids: KgWriter(tx).changes_delete(ids), stop)
            at = rows[-1]["id"]
    return n


async def catch_up(db: KernelDB, org: str, scopes: set[str], *, stop: asyncio.Event | None = None) -> int:
    """Copy the connectors of ``scopes`` again (all of them and the principals when '' is one; with one linked to others, every linked one) and drop the log rows that covers; returns the rows dropped. The drain leaves these
    connectors' rows alone meanwhile (``drainer.BEHIND``). A connector whose copy failed keeps its rows, and so do the rows of no connector and of those linked to it then."""
    t0 = time.perf_counter()
    with bind(_ctx(org)):
        upto = await db.run(lambda tx: tx.fetchval(UPTO))
        copies = {r["id"] for r in await db.run(lambda tx: tx.fetch(COPIES, org))}
    apps = copies if "" in scopes else copies & scopes
    behind = drainer.BEHIND.setdefault(org, set())
    behind |= scopes | apps
    try:
        gate = asyncio.Semaphore(LANES)

        async def one(app_id: str) -> bool:
            async with gate:
                try:
                    return await copy_again(db, org, app_id, stop=stop)
                except Exception as e:      # its changes stay in the log; a projection that gave up (``RuntimeError``) is retried, as in the drain
                    level = logging.WARNING if isinstance(e, RuntimeError) else None
                    error_class.log_failure(logger, "graph.provider.step_failed", e, include_error_text=False, level=level, op="kg_catchup", step="copy", connector_id=app_id)
                    return False
        done = scopes - copies - {""}                 # no copy of it yet: the one to come reads the graph after these rows
        tried: set[str] = set()
        while True:
            order = sorted(apps - tried)
            done |= {a for a, ok in zip(order, await asyncio.gather(*(one(a) for a in order)), strict=True) if ok}
            tried |= apps
            # asked after the copies: a drain beside them may have linked two connectors
            with bind(_ctx(org)):
                linked = {r["id"] for r in await db.run(lambda tx: tx.fetch(LINKED, org))}
            if not linked & (scopes | apps) or linked & copies <= tried:
                break
            apps |= linked & copies
            behind |= apps
        if not linked & apps <= done:
            done -= linked
        if "" in scopes and done >= apps and await principals_again(db, org, stop=stop):
            done.add("")
        n = await drop(db, org, done, upto, stop=stop) if done else 0
    finally:
        drainer.BEHIND.pop(org, None)
        for a in behind:
            drainer.OUTLASTED.pop((org, a), None)
    platform_events.emit("knowledge_graph.changes.drained", stage="catchup", count=n)
    logger.info("kg: %d connector(s) copied again in %.0f s; %d log rows covered", len(done - {""}), time.perf_counter() - t0, n)
    return n


async def run(db: KernelDB, org: str, *, stop: asyncio.Event | None = None) -> int:
    """One look at an org's log: the rows dropped (0: nothing was past replaying)."""
    scopes = await due(db, org)
    return await catch_up(db, org, scopes, stop=stop) if scopes else 0
