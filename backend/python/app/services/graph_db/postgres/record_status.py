"""The indexing status of each record as the listing reads it (``graph.record_status``, graph_0053): its connector, its status and when it last changed, in a row of a few bytes where the document
that says it has a few kilobytes. A trigger keeps the row of every record written since the table was made, in the writer's transaction. :func:`run`, a phase of the kg worker in the connectors service,
reads the records of before it into the table once, in pages of their ids; until the last page is in, the listing asks the documents (:func:`kept`).
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.db import LockTimeout
from app.core.org_context import bind
from app.services.graph_db.postgres.connector_stats import _ctx
from app.services.graph_db.postgres.kg.locks import LOCK_CLASS
from app.services.graph_db.postgres.kg.reader import seeks
from app.services.graph_db.postgres.kg.writers import KgWriter

if TYPE_CHECKING:
    import asyncio

    from app.core.db import KernelDB, Tx

PAGE = 5_000            # records one unit reads in
UNITS_PER_PASS = 25     # units one pass runs for an org
_whole: set[str] = set()      # the orgs this process has seen read whole: a later pass asks nothing about them

_LOCK = "/* pipeshub:graph.record_status_lock */ SELECT pg_try_advisory_xact_lock($1::int, hashtext($2))"
# A writer that waits for a page's row can hold a row the page waits for. The page gives up first, well before the database looks for a deadlock and ends one of the two; a later pass reads it again.
_YIELD = "/* pipeshub:graph.record_status_yield */ SELECT set_config('lock_timeout', '200ms', true)"
# The same lock for a unit that waits for it: the end of the org erase.
_LOCK_WAIT = "/* pipeshub:graph.record_status_lock_wait */ SELECT pg_advisory_xact_lock($1::int, hashtext($2))"
_ANY_NODE = "/* pipeshub:graph.record_status_any_node */ SELECT EXISTS (SELECT 1 FROM graph.nodes WHERE org_id = $1)"
_ERASE = """/* pipeshub:graph.record_status_erase */ WITH d AS (DELETE FROM graph.record_status WHERE org_id = $1
    AND id IN (SELECT id FROM graph.record_status WHERE org_id = $1 LIMIT $2) RETURNING 1) SELECT count(*) FROM d"""
_ERASE_SWEEP = "/* pipeshub:graph.record_status_erase_sweep */ DELETE FROM graph.record_status_sweeps WHERE org_id = $1"
SWEEP = "/* pipeshub:graph.record_status_sweep */ SELECT after, done FROM graph.record_status_sweeps WHERE org_id = $1"
SWEEP_SET = """/* pipeshub:graph.record_status_sweep_set */ INSERT INTO graph.record_status_sweeps (org_id, after, done) VALUES ($1, $2, $3)
    ON CONFLICT (org_id) DO UPDATE SET after = excluded.after, done = excluded.done"""
# The fields as the trigger of graph_0053 reads them. A row that is there is a writer's, of this commit or a later one than the page read: it stays.
FILL = """/* pipeshub:graph.record_status_fill */ WITH p AS MATERIALIZED (SELECT n.id, n.doc->>'connectorId' AS connector, n.doc->>'indexingStatus' AS status,
        coalesce(nullif(n.doc->'sourceLastModifiedTimestamp', 'null'), nullif(n.doc->'updatedAtTimestamp', 'null'), '0') AS at
      FROM graph.nodes n WHERE n.org_id = $1 AND n.coll = 'records' AND n.id > $2 ORDER BY n.id LIMIT $3),
    w AS (INSERT INTO graph.record_status (org_id, id, connector_id, status, updated_ms) SELECT $1, p.id, left(p.connector, 200), left(p.status, 200),
        CASE WHEN jsonb_typeof(p.at) <> 'number' THEN NULL WHEN p.at::numeric >= -9223372036854775808 AND p.at::numeric < 9223372036854775808 THEN trunc(p.at::numeric)::bigint END
      FROM p ORDER BY p.id ON CONFLICT (org_id, id) DO NOTHING)
    SELECT count(*) AS n, max(p.id) AS last FROM p"""


async def kept(tx: Tx, org: str) -> bool:
    """Whether the table holds every record of the org, as of the snapshot of ``tx``."""
    at = await tx.fetchrow(SWEEP, org)
    return at is not None and at["done"]


async def _page(db: KernelDB, org: str) -> bool:
    """Read the next ``PAGE`` records of the org in, in one unit; whether there may be more for this pass."""
    async def go(tx: Tx) -> bool:
        if not await tx.fetchval(_LOCK, LOCK_CLASS, f"{org}|record_status"):
            return False
        at = await tx.fetchrow(SWEEP, org)
        if at is not None and at["done"]:
            _whole.add(org)
            return False
        after = "" if at is None else at["after"]
        await tx.fetchval(_YIELD)
        async with seeks(tx):
            got = await tx.fetchrow(FILL, org, after, PAGE)
        if not got["n"] and not await tx.fetchval(_ANY_NODE, org):
            return False      # nothing of the org is left: it was erased since this pass listed it, and a mark would stay for good
        last, whole = got["last"] or after, got["n"] < PAGE
        await tx.execute(SWEEP_SET, org, last, whole)
        if whole and last:
            await KgWriter(tx).analyze_request(0)      # as after a connector's first load: until the statistics know the org's rows, a total of a status may read all of them
        return not whole
    with bind(_ctx(org)):
        try:
            return await db.run(go, write=True)
        except LockTimeout:
            return False


async def erase_page(tx: Tx, org: str, limit: int) -> int:
    """The end of the org erase (``delete_org_data_page``), once the org has no node: up to ``limit`` status rows that outlived their record; 0 when none is left, and then the mark is gone too.
    Under the lock of :func:`_page`: a page being read in commits first, and one that begins later finds no node of the org and writes nothing."""
    await tx.execute(_LOCK_WAIT, LOCK_CLASS, f"{org}|record_status")
    _whole.discard(org)
    if (gone := int(await tx.fetchval(_ERASE, org, limit) or 0)):
        return gone
    await tx.execute(_ERASE_SWEEP, org)
    return 0


async def run(db: KernelDB, org: str, *, stop: asyncio.Event | None = None) -> int:
    """One pass over an org: at most ``UNITS_PER_PASS`` pages of its records, from where the last pass ended; the pages read that were not the last (0: nothing is left for another pass right away)."""
    done = 0
    while org not in _whole and done < UNITS_PER_PASS and not (stop is not None and stop.is_set()) and await _page(db, org):
        done += 1
    return done
