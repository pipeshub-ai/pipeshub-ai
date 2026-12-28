"""The stored hierarchy depth of kg rows (kg_0035): ``kg.records.hdepth`` is the fewest hierarchy hops from a row's connector (a primary parent or a hierarchy link, through
any row, a deleted one too, as ``kgl.HIER_CHILDREN`` walks them and ``kh_listing._kh_flat_within`` counts them), 0 where the walk from the connector does not reach the row
(NULL until a recompute wrote it).
A listing bounded by depth reads a connector's rows by depth (``kgl.depth_scopes``) instead of reading its whole order to test each row's way up (``kgl.within_sql``).

Exactness. A listing reads stored depths only while ``kg.projection_state.depth_ready`` is positive, in the same snapshot as the rows. :func:`recompute` writes a pending
token (negative) first, walks the connector level by level in short read units, writes the depths that differ in batches (each under the connector's projection lock, after
checking that its token still stands), gives depth 0 to the rows the walk did not reach, and only then puts its token, positive, in place of the pending one, in one
conditional statement. The trigger ``kg.depth_stale()`` sets ``depth_ready`` to NULL, in the writer's transaction, for the connectors whose stored depths a statement
makes wrong (a move, a hierarchy link, a row whose depth ``kg.depth_stale()`` could not give, a row a new or deleted row was the parent of). So a change that commits before the end leaves the connector not ready, one that commits after clears it, and a stopped or partial run never sets it.
A walk that meets a row of another connector (or of none) among the children of the connector's rows stops: a row's depth could then depend on edges of another connector,
whose writes the trigger marks for that connector only, so the connector keeps the listing's walk of each row (never ready).

A sync keeps a ready connector ready: a row it adds gets its depth in the same statement (``kg.depth_stale()``) and an update that moves nothing changes no depth; a
move, a hierarchy link, or a row whose depth cannot be derived clears it. The worker runs :func:`run_due` in a loop of its own (``KgWorker._depth_loop``): connectors
whose copy is finished and that have not been ready for ``QUIET_S``, one at a time. A row a sync adds while a recompute runs is marked -1 (no other write clears
the run's token for it); the run's end derives those rows from their parents under the connector's lock before it sets ready. A new install and an upgraded one fill
their depths the same way.
"""
from __future__ import annotations

import logging
import math
import secrets
import time
from typing import TYPE_CHECKING

import numpy as np

from app import platform_events
from app.core.org_context import bind
from app.services.graph_db.postgres.kg.drainer import _ctx
from app.services.graph_db.postgres.kg.locks import lock_apps
from app.services.graph_db.postgres.kg.writers import KgWriter

if TYPE_CHECKING:
    import asyncio

    from app.core.db import KernelDB, Tx

logger = logging.getLogger(__name__)
PARENTS = 1000            # parents whose children one read of the walk asks for
PAGE = 5000               # children one read returns at most (by key, so one parent with millions of children is read a page at a time)
BATCH = 5000              # depths one write unit writes (the writer's cap)
STORED_PAGE = 5000        # rows one read of the clean-up pass reads
QUIET_S = 30.0            # how long a connector stays not ready before it is recomputed (and again after a run its hierarchy changed under)
FOREIGN_RETRY_S = 3600.0  # how long a connector whose walk met another connector's rows waits before it is walked again
LEASE_S = 120.0           # a pending token this much older than its last renewal is a run that stopped (another process may take the connector over)
BEAT_S = 30.0             # how often a run renews its pending token
DEPTH_MAX = 32767         # the column's bound: a walk deeper than this stops (the connector keeps the per-row walk)
DUE_PER_PASS = 5          # connectors one pass of the loop recomputes for an org

# The children of the parents $2 (sorted) by their primary parent, as kgl.HIER_CHILDREN reads them (any state, kind 2 or 3), a page of $5 in (parent, child) key order
# after ($3, $4): each parent's children by records_parent in key order, so no read returns or sorts more than a page.
CHILDREN = """/* pipeshub:kg.depth_children */ SELECT p.sk AS parent, c.sk AS child, c.sk, c.coll, c.id, c.kind, c.app_sk, c.hdepth
    FROM (SELECT q.sk FROM unnest($2::bigint[]) AS q(sk) WHERE q.sk >= $3 ORDER BY q.sk) p CROSS JOIN LATERAL (
      SELECT c.sk, c.coll, c.id, c.kind, c.app_sk, c.hdepth FROM kg.records c WHERE c.org_id = $1 AND c.parent_sk = p.sk AND c.kind IN (2, 3)
        AND c.sk > CASE WHEN p.sk = $3 THEN $4 ELSE -1 END ORDER BY c.sk LIMIT $5) c
    ORDER BY p.sk, c.sk LIMIT $5"""
# The same by a hierarchy link (links_pkey in key order), each child's row beside it (none: a link to a row kg does not hold, which the walk does not follow).
LINKED = """/* pipeshub:kg.depth_linked */ SELECT p.sk AS parent, l.child_sk AS child, c.sk, c.coll, c.id, c.kind, c.app_sk, c.hdepth
    FROM (SELECT q.sk FROM unnest($2::bigint[]) AS q(sk) WHERE q.sk >= $3 ORDER BY q.sk) p CROSS JOIN LATERAL (
      SELECT l.child_sk FROM kg.links l WHERE l.org_id = $1 AND l.parent_sk = p.sk AND l.kind = 1 AND l.child_sk > CASE WHEN p.sk = $3 THEN $4 ELSE -1 END
        ORDER BY l.child_sk LIMIT $5) l
    LEFT JOIN kg.records c ON c.org_id = $1 AND c.sk = l.child_sk
    ORDER BY p.sk, l.child_sk LIMIT $5"""
# The connector's rows by key after $3 (records_app), $4 at most: the clean-up pass gives depth 0 to those the walk did not reach.
STORED = """/* pipeshub:kg.depth_stored */ SELECT sk, coll, id, kind, hdepth FROM kg.records WHERE org_id = $1 AND app_sk = $2 AND kind IN (2, 3) AND sk > $3
    ORDER BY sk LIMIT $4"""
# The rows a sync added while this run ran (-1, kg.depth_stale(): records_depth_pending) and the rows they name as parents.
ADDED = "/* pipeshub:kg.depth_added */ SELECT sk, coll, id, kind, parent_sk FROM kg.records WHERE org_id = $1 AND app_sk = $2 AND hdepth = -1"
PARENT_ROWS = "/* pipeshub:kg.depth_parents */ SELECT sk, app_sk, kind, hdepth FROM kg.records WHERE org_id = $1 AND sk = ANY($2::bigint[])"
# Which of the sks $3 the connector still holds, each a seek of the primary key (the LIMIT keeps the planner from reading the connector's whole range instead).
STILL_HELD = """/* pipeshub:kg.depth_still_held */ SELECT r.sk FROM unnest($3::bigint[]) AS q(sk)
    CROSS JOIN LATERAL (SELECT k.sk, k.app_sk FROM kg.records k WHERE k.org_id = $1 AND k.sk = q.sk LIMIT 1) r WHERE r.app_sk = $2"""
STATE = "/* pipeshub:kg.depth_state */ SELECT depth_ready FROM kg.projection_state WHERE org_id = $1 AND app_sk = $2"
APP_KEY = "/* pipeshub:kg.depth_app */ SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = $2"
# The connectors of the org whose copy is finished and whose depths are not ready (none, or a pending token), by key.
DUE = """/* pipeshub:kg.depth_due */ SELECT s.app_sk, k.id FROM kg.projection_state s JOIN kg.node_keys k ON k.org_id = s.org_id AND k.coll = 1 AND k.sk = s.app_sk
    WHERE s.org_id = $1 AND s.app_sk <> 0 AND s.backfill_cursor = 'done' AND (s.depth_ready IS NULL OR s.depth_ready < 0) ORDER BY s.app_sk LIMIT $2"""


class Changed(Exception):
    """The connector's pending token no longer stands: its hierarchy changed during the run, or another process took the connector over."""


def _pending() -> int:
    """A pending token: negative, the time it was written (ms) times 1,000 plus a random part, so that another process can tell a stopped run's token (LEASE_S)."""
    return -(int(time.time() * 1000) * 1000 + secrets.randbelow(1000))


def _stale(token: int | None) -> bool:
    """Whether a connector's depth_ready can be taken by a new run: not a pending token, or one not renewed for LEASE_S."""
    return token is None or token > 0 or time.time() * 1000 - (-token // 1000) >= LEASE_S * 1000


def _member(sorted_keys: np.ndarray, keys: np.ndarray) -> np.ndarray:
    """Which of ``keys`` are in ``sorted_keys`` (sorted, unique): a binary search each, never a sort of the whole set."""
    if not len(sorted_keys):
        return np.zeros(len(keys), dtype=bool)
    at = np.minimum(np.searchsorted(sorted_keys, keys), len(sorted_keys) - 1)
    return sorted_keys[at] == keys


class _Run:
    """One recompute's connector and its current pending token (renewed every BEAT_S under the connector's lock, after checking that it still stands)."""

    def __init__(self, db: KernelDB, org: str, app_id: str, app_sk: int, pending: int) -> None:
        self.db, self.org, self.app_id, self.app_sk, self.pending, self.beat = db, org, app_id, app_sk, pending, time.monotonic()

    async def write(self, rows: list[tuple], *, renew: bool = False) -> None:
        """Write depths (none: only renew), under the connector's projection lock: a projection of the connector writes under it, so none commits between the check
        and the write. The walk read its rows before the lock, and a row without children that goes leaves the token standing, so only rows the connector still holds
        are written: the writer inserts a key it does not find, and would put the row that is gone back."""
        if not rows and not (renew and time.monotonic() - self.beat >= BEAT_S):
            return

        async def go(tx: Tx) -> None:
            await lock_apps(tx, self.org, {self.app_id}, org_wide=False)
            if await tx.fetchval(STATE, self.org, self.app_sk) != self.pending:
                raise Changed
            w = KgWriter(tx)
            if rows:
                held = {r["sk"] for r in await tx.fetch(STILL_HELD, self.org, self.app_sk, [r[0] for r in rows])}
                if still := [r for r in rows if r[0] in held]:
                    await w.depth_set(still)
            if time.monotonic() - self.beat >= BEAT_S:
                nxt = _pending()
                await w.depth_pending(self.app_sk, nxt)
                self.pending, self.beat = nxt, time.monotonic()
        await self.db.run(go, write=True)


async def recompute(db: KernelDB, org: str, app_id: str, *, stop: asyncio.Event | None = None) -> str:
    """Compute and store the connector's depths; ``ready`` when they may be read, else why not (``changed``, ``foreign``, ``busy``, ``deep``, ``stopped``, ``none``).
    Under the org bound by the caller. Holds in memory the keys of the rows reached so far (8 bytes each) and one page of rows, never a level's rows."""
    pending = _pending()

    async def begin(tx: Tx) -> int | str | None:
        app_sk = await tx.fetchval(APP_KEY, org, app_id)
        if app_sk is None:
            return None
        await lock_apps(tx, org, {app_id}, org_wide=False)
        if not _stale(await tx.fetchval(STATE, org, app_sk)):
            return "busy"                 # another process's run renewed its token within LEASE_S
        return app_sk if await KgWriter(tx).depth_pending(app_sk, pending) else None
    app_sk = await db.run(begin, write=True)
    if app_sk is None or app_sk == "busy":
        return "none" if app_sk is None else "busy"
    run = _Run(db, org, app_id, app_sk, pending)
    seen = np.array([app_sk], dtype=np.int64)
    frontier = seen
    writes: list[tuple] = []
    try:
        for depth in range(1, DEPTH_MAX + 2):
            if not len(frontier):
                break
            if depth > DEPTH_MAX:
                return "deep"
            level: list[np.ndarray] = []
            for i in range(0, len(frontier), PARENTS):
                part = frontier[i:i + PARENTS].tolist()      # sorted: a level is np.unique's
                for sql in (CHILDREN, LINKED):
                    after = (part[0], -1)
                    while True:
                        if stop is not None and stop.is_set():
                            return "stopped"
                        page = await db.run(lambda tx, s=sql, p=part, a=after: tx.fetch(s, org, p, a[0], a[1], PAGE), custom_plan=True)
                        rows = [r for r in page if r["kind"] in (2, 3)]      # a link to a row kg does not hold, or to an App, leads nowhere
                        if any(r["app_sk"] != app_sk for r in rows):
                            return "foreign"
                        if rows:
                            keys = np.array([r["sk"] for r in rows], dtype=np.int64)
                            new = ~_member(seen, keys)
                            level.append(keys[new])
                            writes += [(r["sk"], r["coll"], r["id"], r["kind"], depth) for r, n in zip(rows, new.tolist(), strict=True) if n and r["hdepth"] != depth]
                        if len(writes) >= BATCH:
                            await run.write(writes)
                            writes = []
                        await run.write([], renew=True)
                        if len(page) < PAGE:
                            break
                        after = (page[-1]["parent"], page[-1]["child"])
            frontier = np.unique(np.concatenate(level)) if level else np.array([], dtype=np.int64)
            seen = np.union1d(seen, frontier)
        last = 0
        while True:                       # the rows the walk did not reach: depth 0, so that a listing reads them as a range of their own
            page = await db.run(lambda tx, a=last: tx.fetch(STORED, org, app_sk, a, STORED_PAGE), custom_plan=True)
            if not page:
                break
            keys = np.array([r["sk"] for r in page], dtype=np.int64)
            writes += [(r["sk"], r["coll"], r["id"], r["kind"], 0) for r, reached in zip(page, _member(seen, keys).tolist(), strict=True)
                       if not reached and r["hdepth"] not in (0, -1)]      # -1: added by a sync during this run, derived at the end
            if len(writes) >= BATCH:
                await run.write(writes)
                writes = []
            await run.write([], renew=True)
            last = page[-1]["sk"]
        await run.write(writes)
        token = secrets.randbits(62) + 1

        async def end(tx: Tx) -> bool:
            await lock_apps(tx, org, {app_id}, org_wide=False)       # no projection of the connector writes until this commits
            if await tx.fetchval(STATE, org, app_sk) != run.pending:
                return False
            added = await _derive_added(tx, org, app_sk)
            if added is None:
                return False
            w = KgWriter(tx)
            if added:
                await w.depth_set(added)
            return await w.depth_ready(app_sk, run.pending, token)
        return "ready" if await db.run(end, write=True) else "changed"
    except Changed:
        return "changed"


async def _derive_added(tx: Tx, org: str, app_sk: int) -> list[tuple] | None:
    """The depths of the rows a sync added during the run (-1), from their parents as kg.depth_stale() gives an added row's: 1 under the connector, one more than a
    parent's, 0 with no parent, a parent not there or not reached; a parent added too is derived first. None when one cannot be derived (a parent of another
    connector, or of no stored depth): the connector is not made ready."""
    rows = {r["sk"]: r for r in await tx.fetch(ADDED, org, app_sk)}
    if not rows:
        return []
    parents = {r["sk"]: r for r in await tx.fetch(PARENT_ROWS, org, sorted({r["parent_sk"] for r in rows.values() if r["parent_sk"] is not None}))}
    got: dict[int, int] = {}
    left = dict(rows)
    while left:
        done = {}
        for sk, r in left.items():
            p = r["parent_sk"]
            if p is None or (p not in parents and p not in rows):
                done[sk] = 0 if p != app_sk else 1
            elif p == app_sk:
                done[sk] = 1
            elif p in rows:
                if p in got:
                    done[sk] = 0 if got[p] == 0 else got[p] + 1
            elif parents[p]["app_sk"] == app_sk and parents[p]["kind"] in (2, 3) and parents[p]["hdepth"] is not None and 0 <= parents[p]["hdepth"] < DEPTH_MAX:
                done[sk] = 0 if parents[p]["hdepth"] == 0 else parents[p]["hdepth"] + 1
            else:
                return None
        if not done:                      # what is left only names rows left as parents: a cycle no way from the connector reaches
            done = dict.fromkeys(left, 0)
        got.update(done)
        for sk in done:
            del left[sk]
    return [(sk, rows[sk]["coll"], rows[sk]["id"], rows[sk]["kind"], d) for sk, d in got.items()]


class DueState:
    """Per connector (org, app id): since when this process has seen it not ready (it is recomputed QUIET_S after that, and again QUIET_S after a run the hierarchy
    changed under), and when its walk met another connector's rows."""

    def __init__(self) -> None:
        self.since: dict[tuple[str, str], float] = {}
        self.foreign: dict[tuple[str, str], float] = {}

    def due_in(self, now: float) -> float:
        """Seconds until the first connector seen not ready here is due for a recompute (negative when one is due already); inf when none waits."""
        return min((max(t + QUIET_S, self.foreign.get(k, -FOREIGN_RETRY_S) + FOREIGN_RETRY_S) for k, t in self.since.items()), default=math.inf) - now


async def run_due(db: KernelDB, org: str, state: DueState, stop: asyncio.Event | None = None) -> int:
    """Recompute up to DUE_PER_PASS connectors of the org that have not been ready for QUIET_S (a move during a sync is often followed by more; an insert or a metadata
    update keeps a connector ready, ``kg.depth_stale()``). The connectors made ready."""
    made = 0
    with bind(_ctx(org)):
        async with db.uow() as tx:
            due = list(await tx.fetch(DUE, org, DUE_PER_PASS + len(state.foreign)))
        now = time.monotonic()
        keys = {(org, r["id"]) for r in due}
        for k in [k for k in state.since if k[0] == org and k not in keys]:      # ready again (or gone): a later loss of ready waits from then
            del state.since[k]
        ripe = [r for r in due if now - state.since.setdefault((org, r["id"]), now) >= QUIET_S
                and now - state.foreign.get((org, r["id"]), -FOREIGN_RETRY_S) >= FOREIGN_RETRY_S]
        for r in ripe[:DUE_PER_PASS]:
            if stop is not None and stop.is_set():
                break
            outcome = await recompute(db, org, r["id"], stop=stop)
            platform_events.emit("knowledge_graph.depth.recomputed", outcome=outcome)
            if outcome == "foreign":
                state.foreign[(org, r["id"])] = time.monotonic()
            if outcome != "ready":
                state.since[(org, r["id"])] = time.monotonic()
            made += outcome == "ready"
    return made
