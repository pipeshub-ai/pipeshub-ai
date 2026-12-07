"""The stored hierarchy depth of kg rows (kg_0035): ``kg.records.hdepth`` is the fewest hierarchy hops from a row's connector (a primary parent or a hierarchy link, through
any row, a deleted one too, as ``kgl.HIER_CHILDREN`` walks them and ``kh_listing._kh_flat_within`` counts them), 0 where the walk from the connector does not reach the row
(NULL until a recompute wrote it).
A listing bounded by depth reads a connector's rows by depth (``kgl.depth_scopes``) instead of reading its whole order to test each row's way up (``kgl.within_sql``).

Exactness. A listing reads stored depths only while ``kg.projection_state.depth_ready`` is positive, in the same snapshot as the rows. :func:`recompute` writes a pending
token (negative) first, walks the connector level by level in short read units, writes the depths that differ in batches (each under the connector's projection lock, after
checking that its token still stands), clears the depths of rows the walk did not reach, and only then puts its token, positive, in place of the pending one, in one
conditional statement. The trigger ``kg.depth_stale()`` sets ``depth_ready`` to NULL, in the writer's transaction, for both ends of every hierarchy edge a statement adds,
removes or changes. So a change that commits before the end leaves the connector not ready, one that commits after clears it, and a stopped or partial run never sets it.
A walk that meets a row of another connector (or of none) among the children of the connector's rows stops: a row's depth could then depend on edges of another connector,
whose writes the trigger marks for that connector only, so the connector keeps the listing's walk of each row (never ready).

The worker runs :func:`run_due` in a loop of its own (``KgWorker._depth_loop``): connectors whose copy is finished and whose depths are not ready, one at a time, once the
org's kg writes have been quiet for ``QUIET_S`` (a recompute during a sync would be cleared by the next write). A new install and an upgraded one fill their depths the same way.
"""
from __future__ import annotations

import logging
import secrets
import time
from typing import TYPE_CHECKING

import numpy as np

from app.core.org_context import bind
from app.services.graph_db.postgres.kg import read as kg_read
from app.services.graph_db.postgres.kg.drainer import _ctx
from app.services.graph_db.postgres.kg.locks import lock_apps
from app.services.graph_db.postgres.kg.writers import KgWriter
from app.telemetry.backend import METRICS_BACKEND

if TYPE_CHECKING:
    import asyncio

    from app.core.db import KernelDB, Tx

logger = logging.getLogger(__name__)
PARENTS = 1000            # parents whose children one read unit of the walk reads
BATCH = 5000              # depths one write unit writes (the writer's cap)
STORED_PAGE = 5000        # rows one read of the clean-up pass reads
QUIET_S = 30.0            # how long an org's kg writes must have been still before its connectors are recomputed
FOREIGN_RETRY_S = 3600.0  # how long a connector whose walk met another connector's rows waits before it is walked again
DEPTH_MAX = 32767         # the column's bound: a walk deeper than this stops (the connector keeps the per-row walk)
DUE_PER_PASS = 5          # connectors one pass of the loop recomputes for an org

# The children of the parents $2 by a primary parent or a hierarchy link, as kgl.HIER_CHILDREN reads them (any state, kind 2 or 3), with what a write of their depth needs.
CHILDREN = """/* pipeshub:kg.depth_children */ SELECT c.sk, c.coll, c.id, c.kind, c.app_sk, c.hdepth FROM unnest($2::bigint[]) AS p(sk) CROSS JOIN LATERAL (
    SELECT c.sk, c.coll, c.id, c.kind, c.app_sk, c.hdepth FROM kg.records c WHERE c.org_id = $1 AND c.parent_sk = p.sk AND c.kind IN (2, 3) OFFSET 0) c
  UNION ALL SELECT c.sk, c.coll, c.id, c.kind, c.app_sk, c.hdepth FROM unnest($2::bigint[]) AS p(sk) CROSS JOIN LATERAL (
    SELECT l.child_sk FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk = p.sk AND l.kind = 1 OFFSET 0) l
    JOIN kg.records c ON c.org_id = $1 AND c.sk = l.child_sk AND c.kind IN (2, 3)"""
# The connector's rows by key after $3 (records_app), $4 at most: the clean-up pass gives depth 0 to those the walk did not reach.
STORED = """/* pipeshub:kg.depth_stored */ SELECT sk, coll, id, kind, hdepth FROM kg.records WHERE org_id = $1 AND app_sk = $2 AND kind IN (2, 3) AND sk > $3
    ORDER BY sk LIMIT $4"""
STATE = "/* pipeshub:kg.depth_state */ SELECT depth_ready FROM kg.projection_state WHERE org_id = $1 AND app_sk = $2"
APP_KEY = "/* pipeshub:kg.depth_app */ SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = $2"
# The connectors of the org whose copy is finished and whose depths are not ready (none, or a pending token a stopped run left), by key.
DUE = """/* pipeshub:kg.depth_due */ SELECT s.app_sk, k.id FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.coll = 1 AND k.sk = s.app_sk
    WHERE s.org_id = $1 AND s.app_sk <> 0 AND s.backfill_cursor = 'done' AND (s.depth_ready IS NULL OR s.depth_ready < 0) ORDER BY s.app_sk LIMIT $2"""
RUNS = METRICS_BACKEND.counter("pipeshub_kg_depth_runs_total", "Recomputes of a connector's stored hierarchy depths, by how they ended (ready; changed: the hierarchy "
                               "changed meanwhile, run again; foreign: the walk met another connector's rows, the listing walks each row; none: no such connector)", ["outcome"])


class Changed(Exception):
    """The connector's pending token no longer stands: its hierarchy changed during the run."""


async def _write(db: KernelDB, org: str, app_id: str, app_sk: int, pending: int, rows: list[tuple]) -> None:
    async def go(tx: Tx) -> None:
        await lock_apps(tx, org, {app_id}, org_wide=False)      # a projection of the connector writes under this lock: none commits between the check and the write
        if await tx.fetchval(STATE, org, app_sk) != pending:
            raise Changed
        await KgWriter(tx).depth_set(rows)
    if rows:
        await db.run(go, write=True)


async def recompute(db: KernelDB, org: str, app_id: str, *, stop: asyncio.Event | None = None) -> str:
    """Compute and store the connector's depths; ``ready`` when they may be read, else why not (``changed``, ``foreign``, ``deep``, ``stopped``, ``none``). Under the org bound
    by the caller."""
    token = secrets.randbits(62) + 1
    pending = -token

    async def begin(tx: Tx) -> int | None:
        app_sk = await tx.fetchval(APP_KEY, org, app_id)
        if app_sk is None:
            return None
        await lock_apps(tx, org, {app_id}, org_wide=False)
        return app_sk if await KgWriter(tx).depth_pending(app_sk, pending) else None
    app_sk = await db.run(begin, write=True)
    if app_sk is None:
        return "none"
    seen = np.array([app_sk], dtype=np.int64)
    frontier = seen
    writes: list[tuple] = []
    try:
        for depth in range(1, DEPTH_MAX + 2):
            if not len(frontier):
                break
            if depth > DEPTH_MAX:
                return "deep"
            found: dict[int, tuple] = {}
            for i in range(0, len(frontier), PARENTS):
                if stop is not None and stop.is_set():
                    return "stopped"
                part = frontier[i:i + PARENTS].tolist()
                for r in await db.run(lambda tx, p=part: tx.fetch(CHILDREN, org, p), custom_plan=True):
                    if r["app_sk"] != app_sk:
                        return "foreign"
                    found.setdefault(r["sk"], (r["coll"], r["id"], r["kind"], r["hdepth"]))
            new = np.fromiter(found, dtype=np.int64, count=len(found))
            new = new[~np.isin(new, seen)]
            seen = np.union1d(seen, new)
            for sk in new.tolist():
                coll, node_id, kind, had = found[sk]
                if had != depth:
                    writes.append((sk, coll, node_id, kind, depth))
                if len(writes) >= BATCH:
                    await _write(db, org, app_id, app_sk, pending, writes)
                    writes = []
            frontier = new
        last = 0
        while True:                       # the rows the walk did not reach: depth 0, so that a listing reads them as a range of their own
            page = await db.run(lambda tx, a=last: tx.fetch(STORED, org, app_sk, a, STORED_PAGE), custom_plan=True)
            if not page:
                break
            keys = np.array([r["sk"] for r in page], dtype=np.int64)
            for r, reached in zip(page, np.isin(keys, seen).tolist(), strict=True):
                if not reached and r["hdepth"] != 0:
                    writes.append((r["sk"], r["coll"], r["id"], r["kind"], 0))
                if len(writes) >= BATCH:
                    await _write(db, org, app_id, app_sk, pending, writes)
                    writes = []
            last = page[-1]["sk"]
        await _write(db, org, app_id, app_sk, pending, writes)

        async def end(tx: Tx) -> bool:
            await lock_apps(tx, org, {app_id}, org_wide=False)
            return await KgWriter(tx).depth_ready(app_sk, pending, token)
        return "ready" if await db.run(end, write=True) else "changed"
    except Changed:
        return "changed"


class DueState:
    """Per org: the kg write epoch last seen and since when, and the connectors whose walk met another connector's rows, with when."""

    def __init__(self) -> None:
        self.epochs: dict[str, tuple[int, float]] = {}
        self.foreign: dict[tuple[str, str], float] = {}


async def run_due(db: KernelDB, org: str, state: DueState, stop: asyncio.Event | None = None) -> int:
    """Recompute up to DUE_PER_PASS connectors of the org whose depths are not ready, once its kg writes have been quiet for QUIET_S. The connectors made ready."""
    made = 0
    with bind(_ctx(org)):
        async with db.uow() as tx:
            epoch = await tx.fetchval(kg_read.EPOCH, org)
            due = list(await tx.fetch(DUE, org, DUE_PER_PASS + len(state.foreign)))
        now = time.monotonic()
        seen_epoch, since = state.epochs.get(org, (None, now))
        if seen_epoch != epoch:
            state.epochs[org] = (epoch, now)
            return 0
        if now - since < QUIET_S:
            return 0
        for r in [r for r in due if now - state.foreign.get((org, r["id"]), -FOREIGN_RETRY_S) >= FOREIGN_RETRY_S][:DUE_PER_PASS]:
            if stop is not None and stop.is_set():
                break
            outcome = await recompute(db, org, r["id"], stop=stop)
            RUNS.inc(outcome)
            if outcome == "foreign":
                state.foreign[(org, r["id"])] = time.monotonic()
            made += outcome == "ready"
        state.epochs.pop(org, None)          # its own writes moved the epoch: the next connector waits for quiet again
    return made
