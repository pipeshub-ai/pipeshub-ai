"""The PostgreSQL ``ChangeFeed``: the copy's reads of the capture tables, on a connection of the import role.

Position is ``(txid, seq)``. A sequence value is taken when a row is inserted but becomes visible when its transaction commits, so a
transaction holding seq 10 can commit after one holding seq 11: a seq cursor would pass 10 for good. Every transaction with an id below
the snapshot's xmin has ended, so nothing can appear behind a ``(txid, seq)`` cursor that stays below it. A row is also held back from
the first one at or above the writers' floor (the lowest position a writer has not settled, from ``capture_heartbeat``), so a key is
not re-read from the source before its write there has ended.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.services.graph_db.capture.ports import Change, Intent, Point

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import asyncpg

PAGE = 1000

# One statement, one snapshot: the xmin bound, the floor and the rows are read together. Under row security any other login reads only
# its own org's intents, which would look like "nothing pending", so the statement says whether the login is the import role.
_READ = """
WITH bound AS (
  SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint AS xmin,
         (SELECT min(h.floor_seq) FROM migration.capture_heartbeat h) AS floor,
         pg_has_role(current_user, 'pipeshub_import', 'USAGE') AS importer
)
SELECT b.importer, b.floor, c.txid, c.seq, c.org_id, c.op, c.coll, c.key, c.edge_coll, c.direction, c.to_coll, c.to_key, c.field
FROM bound b LEFT JOIN LATERAL (
  SELECT * FROM (
    (SELECT g.txid, g.seq, g.org_id, g.op::text AS op, g.coll, g.key, g.edge_coll, g.direction::text AS direction, g.to_coll, g.to_key,
            g.field
     FROM migration.graph_capture g WHERE b.importer AND (g.txid, g.seq) > ($1, $2) AND g.txid < b.xmin ORDER BY g.txid, g.seq LIMIT $3)
    UNION ALL
    (SELECT m.txid, m.seq, NULL, 'C', m.coll, NULL, '', '-', '', '', ''
     FROM migration.capture_marker m WHERE b.importer AND (m.txid, m.seq) > ($1, $2) AND m.txid < b.xmin ORDER BY m.txid, m.seq LIMIT $3)
  ) u ORDER BY u.txid, u.seq LIMIT $3
) c ON true
ORDER BY c.txid, c.seq
"""

# Monotonic: a smaller point never moves the cursor back.
_ACK = """
INSERT INTO migration.capture_cursor AS c (consumer, upto_txid, upto_seq) VALUES ($1, $2, $3)
ON CONFLICT (consumer) DO UPDATE SET upto_txid = excluded.upto_txid, upto_seq = excluded.upto_seq, acked_at = clock_timestamp()
WHERE (c.upto_txid, c.upto_seq) < (excluded.upto_txid, excluded.upto_seq)
"""


class PostgresChangeFeed:
    """``read``, ``ack``, ``acked`` and ``keys_since`` of ``ChangeFeed``. ``db`` is a connection of the import role, which logs in only
    while a ``graph_migration`` job runs (``backend/db/surface.py``). Markers come in the same order as intents, with no org."""

    def __init__(self, db: asyncpg.Connection, consumer: str = "graph") -> None:
        self.db, self.consumer = db, consumer

    async def read(self, after: Point, limit: int) -> list[Change]:
        rows = await self.db.fetch(_READ, after[0], after[1], limit)
        if not rows[0]["importer"]:
            raise PermissionError("the capture feed is read as the import role")
        floor = rows[0]["floor"]
        changes: list[Change] = []
        for r in rows:
            if r["seq"] is None or (floor is not None and r["seq"] >= floor):
                break
            intent = Intent(r["op"], r["coll"], r["key"], r["edge_coll"], r["direction"], r["to_coll"], r["to_key"], r["field"])
            changes.append(Change(r["txid"], r["seq"], r["org_id"], intent))
        return changes

    async def ack(self, point: Point) -> None:
        await self.db.execute(_ACK, self.consumer, point[0], point[1])

    async def acked(self) -> Point:
        row = await self.db.fetchrow("SELECT upto_txid, upto_seq FROM migration.capture_cursor WHERE consumer = $1", self.consumer)
        return (row["upto_txid"], row["upto_seq"]) if row else (0, 0)

    async def keys_since(self, point: Point) -> AsyncIterator[Change]:
        while page := await self.read(point, PAGE):
            for change in page:
                yield change
            point = (page[-1].txid, page[-1].seq)
