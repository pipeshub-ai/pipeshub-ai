"""The PostgreSQL ``ChangeFeed``: the copy's reads of the capture tables, on a connection of the import role, and its cursor, on a
connection of the migrate role.

Position is ``(txid, seq)``. A sequence value is taken when a row is inserted but becomes visible when its transaction commits, so a
transaction holding seq 10 can commit after one holding seq 11: a seq cursor would pass 10 for good. Every transaction with an id below
the snapshot's xmin has ended, so nothing can appear behind a ``(txid, seq)`` cursor that stays below it. A row is also held back from
the first one at or above the writers' floor (the lowest position any writer has not settled, from ``capture_heartbeat``), so a key is
not re-read from the source before its write there has ended. It stops there: rows after it in ``(txid, seq)`` order are not handed out
either, even those below the floor, since a cursor moved past them would pass the held row for good. Only the rows of writers still on
their lease (a heartbeat within ``lease_s``) count, so a writer that stopped without its row being removed does not hold the feed for
good; a writer stops capturing writes before its own lease can run out (the graph_db guide, "Arming").

Everything is of one epoch: the feed reads only that epoch's rows, and its cursor row is that epoch's, moved only while the epoch is armed.

xmin is the oldest transaction of the whole cluster, so any long transaction holds the feed back, the copy's own included: the copy
does not read the feed while a write transaction of its own is open.
"""
from __future__ import annotations

import math
from typing import TYPE_CHECKING

from app.services.graph_db.capture.ports import (
    Change,
    FeedHeldBack,
    Intent,
    Point,
    StaleEpoch,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import asyncpg

PAGE = 1000
_END = (2**63 - 1, 2**63 - 1)

# One statement, one snapshot: the xmin bound, the floor and the rows are read together. Under row security any other login reads only
# its own org's intents, which would look like "nothing pending", so the statement says whether the login is the import role.
_READ = """
WITH bound AS (
  SELECT pg_snapshot_xmin(pg_current_snapshot())::text::bigint AS xmin,
         (SELECT min(h.floor_seq) FROM migration.capture_heartbeat h WHERE h.seen_at > now() - make_interval(secs => $6)) AS floor,
         pg_has_role(current_user, 'pipeshub_import', 'USAGE') AS importer
)
SELECT b.importer, b.floor, b.xmin, c.txid, c.seq, c.org_id, c.op, c.coll, c.key, c.edge_coll, c.direction, c.to_coll, c.to_key, c.field
FROM bound b LEFT JOIN LATERAL (
  SELECT * FROM (
    (SELECT g.txid, g.seq, g.org_id, g.op::text AS op, g.coll, g.key, g.edge_coll, g.direction::text AS direction, g.to_coll, g.to_key,
            g.field
     FROM migration.graph_capture g WHERE b.importer AND g.epoch = $7 AND (g.txid, g.seq) > ($1, $2) AND (g.txid, g.seq) <= ($4, $5) AND g.txid < b.xmin ORDER BY g.txid, g.seq LIMIT $3)
    UNION ALL
    (SELECT m.txid, m.seq, NULL, 'C', m.coll, NULL, '', '-', '', '', ''
     FROM migration.capture_marker m WHERE b.importer AND m.epoch = $7 AND (m.txid, m.seq) > ($1, $2) AND (m.txid, m.seq) <= ($4, $5) AND m.txid < b.xmin ORDER BY m.txid, m.seq LIMIT $3)
  ) u ORDER BY u.txid, u.seq LIMIT $3
) c ON true
ORDER BY c.txid, c.seq
"""

# Monotonic: a smaller point never moves the cursor back. It writes only while its epoch is armed, and says whether it was: no row
# written means either a stale epoch (raised) or a point that did not advance (silent).
_ACK = """
WITH k AS (SELECT c.epoch FROM migration.capture_control c WHERE c.epoch = $4 AND c.state = 'armed'),
w AS (
  INSERT INTO migration.capture_cursor AS c (epoch, consumer, upto_txid, upto_seq) SELECT k.epoch, $1, $2, $3 FROM k
  ON CONFLICT (epoch, consumer) DO UPDATE SET upto_txid = excluded.upto_txid, upto_seq = excluded.upto_seq, acked_at = clock_timestamp()
  WHERE (c.upto_txid, c.upto_seq) < (excluded.upto_txid, excluded.upto_seq)
)
SELECT EXISTS (SELECT 1 FROM k)
"""


class PostgresChangeFeed:
    """Partial ``ChangeFeed``: ``read``, ``ack``, ``acked`` and ``keys_since``. ``db`` is a connection of the import role, which logs in
    only while a ``graph_migration`` job runs (``backend/db/surface.py``); ``cursor_db`` is one of the migrate role, the only role that
    may move the cursor. ``epoch`` is the move's, and ``lease_s`` how long a heartbeat holds the floor: the same value the writers
    fence themselves by. ``cursor_db`` is used outside a transaction and by one task at a time: an ack inside an open transaction is
    not durable until it commits, and that transaction's xmin holds the feed back. Markers come in the same order as intents, with no
    org."""

    def __init__(self, db: asyncpg.Connection, cursor_db: asyncpg.Connection, epoch: int, lease_s: float, consumer: str = "graph") -> None:
        lease_s = float(lease_s)
        # a lease of 0 counts no heartbeat, so the floor is empty and a key still being written is handed out; make_interval refuses inf
        if not (lease_s > 0 and math.isfinite(lease_s)):
            raise ValueError("lease_s must be a positive, finite number of seconds")
        self.db, self.cursor_db, self.epoch, self.lease_s, self.consumer = db, cursor_db, epoch, lease_s, consumer

    async def read(self, after: Point, limit: int) -> list[Change]:
        return (await self._page(after, limit, _END))[0]

    async def _page(self, after: Point, limit: int, until: Point) -> tuple[list[Change], bool, int]:
        """The changes after ``after`` up to ``until``, whether the floor stopped them, and the snapshot's xmin."""
        rows = await self.db.fetch(_READ, after[0], after[1], limit, until[0], until[1], self.lease_s, self.epoch)
        if not rows[0]["importer"]:
            raise PermissionError("the capture feed is read as the import role")
        floor = rows[0]["floor"]
        changes: list[Change] = []
        for r in rows:
            if r["seq"] is None:
                break
            if floor is not None and r["seq"] >= floor:
                return changes, True, rows[0]["xmin"]
            intent = Intent(r["op"], r["coll"], r["key"], r["edge_coll"], r["direction"], r["to_coll"], r["to_key"], r["field"])
            changes.append(Change(r["txid"], r["seq"], r["org_id"], intent))
        return changes, False, rows[0]["xmin"]

    async def ack(self, point: Point) -> None:
        if not await self.cursor_db.fetchval(_ACK, self.consumer, point[0], point[1], self.epoch):
            raise StaleEpoch(self.epoch)

    async def acked(self) -> Point:
        row = await self.cursor_db.fetchrow("SELECT upto_txid, upto_seq FROM migration.capture_cursor WHERE epoch = $1 AND consumer = $2",
                                            self.epoch, self.consumer)
        return (row["upto_txid"], row["upto_seq"]) if row else (0, 0)

    async def keys_since(self, point: Point, until: Point) -> AsyncIterator[Change]:
        """Every change after ``point`` up to ``until``, or ``FeedHeldBack`` once the floor or a transaction still open stops it short."""
        while True:
            changes, held, xmin = await self._page(point, PAGE, until)
            for change in changes:
                yield change
            if changes:
                point = (changes[-1].txid, changes[-1].seq)
            if held:
                raise FeedHeldBack(point)
            if len(changes) < PAGE:
                if xmin <= until[0]:  # a transaction at or below the requested point is still open: it may add a change before it
                    raise FeedHeldBack(point)
                return
