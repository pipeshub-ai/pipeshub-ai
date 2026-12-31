"""The PostgreSQL work queue behind ``MESSAGE_BROKER=postgres``: Redis Streams semantics on three tables.

* **Topics and groups.** A message is stored once (``queue_messages``); every consumer group on its topic gets a delivery row
  (``queue_deliveries``), so groups ack, retry and dead-letter independently, as consumer groups do on a stream. A group created with
  ``from_start`` replays what is retained; an ephemeral group starts at the tail and is dropped when its process stops refreshing it.
* **Claim.** ``FOR UPDATE SKIP LOCKED`` over the open deliveries of a group in message order, so concurrent claimers never block each
  other or take the same row. A claim counts one attempt and hides the row until ``locked_until`` (the pending list's idle time);
  an expired claim is handed out again, which is the XAUTOCLAIM redelivery.
* **Ack** deletes the delivery; the message goes when its last delivery does, with the next sweep of the consumer that acked it. **Nack** makes
  the row visible again after a backoff.
  A delivery past ``max_attempts`` is marked ``dead`` (kept for inspection).
* **Wake-up** is NOTIFY on ``pipeshub_queue`` with the topic as payload; a consumer with a LISTEN connection sleeps until
  a notification or the next retry/claim expiry (the connection is pinged, and a lost one is re-established and re-read), a consumer
  without one polls.
"""

from __future__ import annotations

import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.core.db import notify
from app.services.pg_runtime import QUEUE_CHANNEL, RuntimeDb
from app.utils.log_redaction import redact_secrets_in_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

_GROUPS = """/* pipeshub:queue.groups */
SELECT group_id FROM platform.queue_groups WHERE topic = $1 FOR SHARE"""
_INSERT = """/* pipeshub:queue.publish */
WITH m AS (  -- clock_timestamp(), not the column's now(): a publish that joins a longer transaction is as old as its row, not as the transaction
  INSERT INTO platform.queue_messages (topic, msg_key, value, created_at)
  SELECT $1, u.k, u.v, clock_timestamp() FROM unnest($2::text[], $3::text[]) WITH ORDINALITY AS u(k, v, ord) ORDER BY u.ord
  RETURNING id, msg_key),
l AS (  -- ids are assigned in ord order, so the n-th id is the n-th message
  SELECT m.id, m.msg_key, ($5::text[])[row_number() OVER (ORDER BY m.id)] AS lane_key FROM m)
INSERT INTO platform.queue_deliveries (group_id, topic, message_id, msg_key, lane_key)
SELECT g, $1, l.id, l.msg_key, l.lane_key FROM l CROSS JOIN unnest($4::text[]) AS g"""
_LOCK_GROUPS = """/* pipeshub:queue.lockgroups */
LOCK TABLE platform.queue_groups IN EXCLUSIVE MODE"""
_ADD_GROUP = """/* pipeshub:queue.addgroup */
INSERT INTO platform.queue_groups (topic, group_id, ephemeral) VALUES ($1, $2, $3)
ON CONFLICT (topic, group_id) DO UPDATE SET seen_at = now() RETURNING (xmax = 0) AS created"""
# shortcut: a backfilled delivery has no lane (the lane lives on deliveries only), so a new replaying group claims its backlog
# oldest first; store the lane on queue_messages if replaying groups ever carry indexing load.
_BACKFILL = """/* pipeshub:queue.backfill */
INSERT INTO platform.queue_deliveries (group_id, topic, message_id, msg_key)
SELECT $2, topic, id, msg_key FROM platform.queue_messages WHERE topic = $1 ORDER BY id"""
_DROP_GROUP_DELIVERIES = """/* pipeshub:queue.dropdeliveries */
DELETE FROM platform.queue_deliveries WHERE group_id = $1 AND topic = $2"""
_DROP_GROUP = """/* pipeshub:queue.dropgroup */
DELETE FROM platform.queue_groups WHERE group_id = $1 AND topic = $2"""
_TOUCH = """/* pipeshub:queue.touch */
UPDATE platform.queue_groups SET seen_at = now() WHERE group_id = $1 AND topic = ANY($2::text[])"""
# Fair claims. A delivery's lane is its '<org>/<connector>' (NULL: one lane of its own). The claim walks the distinct lanes
# of the group's open deliveries (a skip scan of queue_deliveries_lane), reads the oldest claimable few of each, and hands
# them out round-robin: orgs take turns, and within an org its connectors take turns, so one connector's backlog no longer
# holds back everything queued behind it. $6 rotates who goes first: the org every claim, an org's connectors once
# per round of orgs ($6 / orgs), so one-row claims reach every connector of every org. Candidates are read without a lock and locked at the end
# in that order (FOR UPDATE ... SKIP LOCKED under the LIMIT), so two claimers take different rows, as the plain scan did.
def _fair_claim(name: str, claimable: str) -> str:
    return f"""/* pipeshub:queue.{name} */
WITH RECURSIVE lanes(l) AS (
  (SELECT coalesce(lane_key, '') FROM platform.queue_deliveries
   WHERE group_id = $1 AND topic = ($2::text[])[1] AND status IN ('ready', 'claimed') ORDER BY 1 LIMIT 1)
  UNION ALL
  SELECT (SELECT coalesce(d.lane_key, '') FROM platform.queue_deliveries d
          WHERE d.group_id = $1 AND d.topic = ($2::text[])[1] AND d.status IN ('ready', 'claimed') AND coalesce(d.lane_key, '') > lanes.l
          ORDER BY 1 LIMIT 1)
  FROM lanes WHERE lanes.l IS NOT NULL),
cand AS (
  SELECT lanes.l, c.message_id, row_number() OVER (PARTITION BY lanes.l ORDER BY c.message_id) AS r
  FROM lanes CROSS JOIN LATERAL (
    SELECT d.message_id FROM platform.queue_deliveries d
    WHERE d.group_id = $1 AND d.topic = ($2::text[])[1] AND coalesce(d.lane_key, '') = lanes.l AND d.status IN ('ready', 'claimed')
      AND ((d.status = 'ready' AND d.visible_at <= now()) OR (d.status = 'claimed' AND d.locked_until <= now())){claimable}
    ORDER BY d.message_id LIMIT $3) c
  WHERE lanes.l IS NOT NULL),
lanes_of AS (
  SELECT l, split_part(l, '/', 1) AS org, dense_rank() OVER (PARTITION BY split_part(l, '/', 1) ORDER BY l) AS i,
         count(*) OVER (PARTITION BY split_part(l, '/', 1)) AS n, dense_rank() OVER (ORDER BY split_part(l, '/', 1)) AS o
  FROM (SELECT DISTINCT l FROM cand) x),
orgs_of AS (SELECT *, max(o) OVER () AS m FROM lanes_of),
ranked AS (
  SELECT c.message_id, (c.r - 1) * f.n + (f.i - 1 + $6::bigint / f.m) % f.n AS turn, (f.o - 1 + $6::bigint) % f.m AS org_turn
  FROM cand c JOIN orgs_of f ON f.l = c.l),
picked AS (
  SELECT d.group_id, d.topic, d.message_id FROM ranked t JOIN platform.queue_deliveries d
    ON d.group_id = $1 AND d.topic = ($2::text[])[1] AND d.message_id = t.message_id
  -- the ANY lets the planner see a few primary-key probes, not a join it might hash over the whole backlog
  WHERE d.message_id = ANY(ARRAY(SELECT message_id FROM ranked))
    AND ((d.status = 'ready' AND d.visible_at <= now()) OR (d.status = 'claimed' AND d.locked_until <= now()))
  ORDER BY t.turn, t.org_turn, t.message_id LIMIT $3 FOR UPDATE OF d SKIP LOCKED),
upd AS (
  UPDATE platform.queue_deliveries d
  SET status = 'claimed', attempts = d.attempts + 1, locked_until = now() + make_interval(secs => $4::double precision), consumer = $5
  FROM picked p WHERE d.group_id = p.group_id AND d.topic = p.topic AND d.message_id = p.message_id
  RETURNING d.topic, d.message_id, d.attempts, d.admission_ms, d.admission_mac)
SELECT u.topic, u.message_id, u.attempts, m.value, m.msg_key, u.admission_ms, u.admission_mac,
  extract(epoch FROM m.created_at)::double precision AS accepted_at
FROM upd u JOIN platform.queue_messages m ON m.id = u.message_id ORDER BY u.message_id"""


_CLAIM = _fair_claim("claim", "")
# Per-key order. Serialised per group by a transaction-scoped advisory lock, so a claimer sees what the previous one claimed and
# committed. A delivery is handed out only when no other delivery of its key (same group and topic) is open AND earlier, and none is
# held by a live claim whatever its id (ids follow the sequence, not commit order: a late-committing earlier message must not start
# beside a later one already running). Both are probes of queue_deliveries_key, so the claim costs O(batch), not O(backlog). Group and
# topic are compared as (col || '') so that no other index can serve the probe: PostgreSQL 18 skip-scans the primary key on the topic alone
# and walks the whole backlog for each candidate.
_LOCK_ORDERED = """/* pipeshub:queue.lockordered */
SELECT pg_advisory_xact_lock(7401, hashtext($1 || '/' || $2))"""
_CLAIM_ORDERED = _fair_claim("claimordered", """
      AND (d.msg_key IS NULL OR NOT EXISTS (
        SELECT 1 FROM platform.queue_deliveries e
        WHERE e.msg_key = d.msg_key AND (e.group_id || '') = $1 AND (e.topic || '') = ($2::text[])[1] AND e.message_id <> d.message_id
          AND e.status <> 'dead'   -- open: ready or claimed (an acked row is gone); not IN (...), see queue_deliveries_key
          AND (e.message_id < d.message_id OR (e.status = 'claimed' AND e.locked_until > now()))))""")
# Seconds until the next delivery of this group becomes claimable (a retry backoff ending, or a claim expiring); NULL when none is open.
_NEXT_DUE = """/* pipeshub:queue.nextdue */
SELECT extract(epoch FROM min(CASE WHEN status = 'ready' THEN visible_at ELSE locked_until END) - now())::double precision AS secs
FROM platform.queue_deliveries WHERE group_id = $1 AND topic = ANY($2::text[]) AND status IN ('ready', 'claimed')"""
_ACK = """/* pipeshub:queue.ack */
DELETE FROM platform.queue_deliveries WHERE group_id = $1 AND topic = $2 AND message_id = $3 AND attempts = $4 AND status = 'claimed'"""
_NACK = """/* pipeshub:queue.nack */
UPDATE platform.queue_deliveries SET status = 'ready', locked_until = NULL, consumer = NULL, last_error = $5,
  attempts = attempts - $7::int,
  visible_at = now() + make_interval(secs => $6::double precision),
  admission_ms = COALESCE($8::bigint, admission_ms), admission_mac = COALESCE($9::text, admission_mac)
WHERE group_id = $1 AND topic = $2 AND message_id = $3 AND attempts = $4 AND status = 'claimed'"""
_ADMIT = """/* pipeshub:queue.admit */
UPDATE platform.queue_deliveries SET admission_ms = $5, admission_mac = $6
WHERE group_id = $1 AND topic = $2 AND message_id = $3 AND attempts = $4 AND status = 'claimed'"""
_REISSUE = """/* pipeshub:queue.reissue */
UPDATE platform.queue_messages SET value = $2 WHERE id = $1"""
_DEAD = """/* pipeshub:queue.dead */
UPDATE platform.queue_deliveries SET status = 'dead', locked_until = NULL, visible_at = now(), last_error = $5
WHERE group_id = $1 AND topic = $2 AND message_id = $3 AND attempts = $4 AND status = 'claimed'"""
_HAS_DEAD = """/* pipeshub:queue.hasdead */
SELECT EXISTS (SELECT 1 FROM platform.queue_deliveries WHERE topic = $1 AND msg_key = $2 AND status = 'dead')"""
_EXTEND = """/* pipeshub:queue.extend */
UPDATE platform.queue_deliveries d SET locked_until = now() + make_interval(secs => $5::double precision)
FROM unnest($2::text[], $3::bigint[], $4::int[]) AS x(topic, message_id, attempts)
WHERE d.group_id = $1 AND d.topic = x.topic AND d.message_id = x.message_id AND d.attempts = x.attempts AND d.status = 'claimed'"""
_SWEEP_FINISHED = """/* pipeshub:queue.sweepfinished */
DELETE FROM platform.queue_messages m WHERE m.id = ANY($1::bigint[])
  AND NOT EXISTS (SELECT 1 FROM platform.queue_deliveries d WHERE d.message_id = m.id)
  AND EXISTS (SELECT 1 FROM platform.queue_groups g WHERE g.topic = m.topic)"""      # of a topic with no group the search keeps it a while, for a new group that replays
# These two find their rows by reading both tables, the backlog included: see ``PgQueue.sweep`` for how often.
_SWEEP_MESSAGES = """/* pipeshub:queue.sweepmessages */
DELETE FROM platform.queue_messages WHERE id IN (
  SELECT m.id FROM platform.queue_messages m
  WHERE NOT EXISTS (SELECT 1 FROM platform.queue_deliveries d WHERE d.message_id = m.id)
    AND (EXISTS (SELECT 1 FROM platform.queue_groups g WHERE g.topic = m.topic) OR m.created_at < now() - make_interval(secs => $1::double precision))
  LIMIT $2)"""
_SWEEP_DEAD = """/* pipeshub:queue.sweepdead */
DELETE FROM platform.queue_deliveries WHERE (group_id, topic, message_id) IN (
  SELECT group_id, topic, message_id FROM platform.queue_deliveries
  WHERE status = 'dead' AND visible_at < now() - make_interval(secs => $1::double precision) LIMIT $2)"""
_SWEEP_GROUPS = """/* pipeshub:queue.sweepgroups */
WITH gone AS (DELETE FROM platform.queue_groups WHERE ephemeral AND seen_at < now() - make_interval(secs => $1::double precision)
              RETURNING group_id, topic)
DELETE FROM platform.queue_deliveries d USING gone WHERE d.group_id = gone.group_id AND d.topic = gone.topic"""
# A durable group nobody has read for $1 seconds: not refreshed (consumers touch every group they read) and nothing of it
# claimed, or claimed within that time (a claim sets locked_until a visibility timeout ahead).
_STALE_DURABLE = """/* pipeshub:queue.staledurable */
SELECT g.topic, g.group_id FROM platform.queue_groups g
WHERE NOT g.ephemeral AND g.seen_at < now() - make_interval(secs => $1::double precision)
  AND NOT EXISTS (SELECT 1 FROM platform.queue_deliveries d WHERE d.group_id = g.group_id AND d.topic = g.topic
    AND (d.status = 'claimed' OR d.locked_until > now() - make_interval(secs => $1::double precision)))
ORDER BY g.topic, g.group_id LIMIT $2"""
_STILL_STALE = """EXISTS (SELECT 1 FROM platform.queue_groups g WHERE g.group_id = $1 AND g.topic = $2 AND NOT g.ephemeral
  AND g.seen_at < now() - make_interval(secs => $3::double precision))"""
_DROP_STALE_DELIVERIES = f"""/* pipeshub:queue.dropstaledeliveries */
DELETE FROM platform.queue_deliveries WHERE (group_id, topic, message_id) IN (
  SELECT group_id, topic, message_id FROM platform.queue_deliveries WHERE group_id = $1 AND topic = $2 LIMIT $4)
  AND {_STILL_STALE}"""
_DROP_STALE_GROUP = """/* pipeshub:queue.dropstalegroup */
DELETE FROM platform.queue_groups WHERE group_id = $1 AND topic = $2 AND NOT ephemeral
  AND seen_at < now() - make_interval(secs => $3::double precision)"""
_BACKLOG = """/* pipeshub:queue.backlog */
SELECT status, count(*) AS n FROM platform.queue_deliveries WHERE group_id = $1 AND topic = ANY($2::text[]) GROUP BY status"""
_TOPICS = """/* pipeshub:queue.topics */
SELECT DISTINCT topic FROM platform.queue_groups UNION SELECT DISTINCT topic FROM platform.queue_messages ORDER BY 1"""


#: Set by :func:`joined_to`: runs a function on the open unit of work of a write that the published messages must commit with.
_JOINED: ContextVar[Callable[[Callable[[Any], Awaitable[None]]], Awaitable[Any]] | None] = ContextVar("pg_queue_joined", default=None)


@contextmanager
def joined_to(run: Callable[[Callable[[Any], Awaitable[None]]], Awaitable[Any]]) -> Iterator[None]:
    """Publishes in the block go into the transaction ``run`` executes in, so they are delivered exactly when it commits."""
    token = _JOINED.set(run)
    try:
        yield
    finally:
        _JOINED.reset(token)


def joined() -> bool:
    return _JOINED.get() is not None


def stored_error(error: str) -> str:
    """The text kept in ``last_error``: redacted first, then cut, so the cut cannot leave half a secret."""
    return redact_secrets_in_text(error)[:500]


@dataclass(frozen=True, slots=True)
class Delivery:
    topic: str
    message_id: int
    attempts: int
    value: str
    key: str | None
    admission_ms: int | None = None   # when a consumer admitted this delivery's message, and the MAC that proves it (see app.core.envelope)
    admission_mac: str | None = None
    accepted_at: float | None = None   # when the queue took the message, by the database's clock (epoch seconds)


class PgQueue:
    def __init__(self, runtime: RuntimeDb | None = None) -> None:
        self.rt = runtime or RuntimeDb()
        self._finished: deque[int] = deque(maxlen=self.FINISHED_MAX)   # messages acknowledged here since the last sweep
        self._next_search = 0.0

    async def _write(self):  # noqa: ANN202
        return (await self.rt.db()).runtime_uow(write=True)

    async def publish(self, topic: str, items: list[tuple[str | None, str]], lanes: list[str | None] | None = None) -> None:
        """Append messages in order; one transaction, one NOTIFY. Inside :func:`joined_to`, the joined transaction instead.
        ``lanes``: each message's lane ('<org>/<connector>'), which the claim takes in turn; None for none."""
        if not items:
            return
        if (run := _JOINED.get()) is not None:
            async def at_commit(tx: Any) -> None:  # noqa: ANN401 - the unit of work
                # Written last, right before COMMIT: the group read's FOR SHARE, which a group being created waits for (ensure_group),
                # is then held no longer than by a publish in a transaction of its own, not for the rest of the joined write.
                tx.before_commit.append(lambda t: self.publish_in(t, topic, items, lanes))

            await run(at_commit)
            return
        async with await self._write() as tx:
            await self.publish_in(tx, topic, items, lanes)

    @staticmethod
    async def publish_in(
        tx: Any, topic: str, items: list[tuple[str | None, str]], lanes: list[str | None] | None = None  # noqa: ANN401 - the unit of work
    ) -> None:
        # FOR SHARE on the group rows conflicts with add_group's table lock: a group is either seen here or backfilled from this
        # message, never neither.
        groups = [r["group_id"] for r in await tx.fetch(_GROUPS, topic)]
        await tx.execute(_INSERT, topic, [k for k, _ in items], [v for _, v in items], groups, lanes or [None] * len(items))
        await notify(tx, QUEUE_CHANNEL, topic)  # sent at COMMIT, so a consumer wakes only for what committed

    async def ensure_group(
        self, topic: str, group_id: str, *, from_start: bool, ephemeral: bool = False
    ) -> bool:
        """Create the group if absent (and, for a group that replays, give it the retained messages). True when created."""
        async with await self._write() as tx:
            await tx.execute(_LOCK_GROUPS)
            created = await tx.fetchval(_ADD_GROUP, topic, group_id, ephemeral)
            if created and from_start and not ephemeral:
                await tx.execute(_BACKFILL, topic, group_id)
            return bool(created)

    async def drop_group(self, topic: str, group_id: str) -> None:
        async with await self._write() as tx:
            await tx.execute(_DROP_GROUP_DELIVERIES, group_id, topic)
            await tx.execute(_DROP_GROUP, group_id, topic)

    async def touch(self, group_id: str, topics: list[str]) -> None:
        async with await self._write() as tx:
            await tx.execute(_TOUCH, group_id, topics)

    async def claim(
        self,
        group_id: str,
        topics: list[str],
        consumer: str,
        limit: int,
        visibility_s: float,
        *,
        ordered: bool = False,
    ) -> list[Delivery]:
        """``ordered``: nothing is handed out while an earlier delivery with the same message key is open (per-record or per-connector order).
        One topic at a time (a single-topic predicate lets the planner walk the group's open deliveries in message order and stop at the
        limit; an ``ANY`` over topics makes it sort the whole backlog); with several topics the starting one rotates, and so does
        the org and connector that a topic's claim serves first."""
        out: list[Delivery] = []
        self._rr = (getattr(self, "_rr", -1) + 1) % max(len(topics), 1)
        for topic in topics[self._rr :] + topics[: self._rr]:
            if len(out) >= limit:
                break
            out += await self._claim_one(
                group_id,
                topic,
                consumer,
                limit - len(out),
                visibility_s,
                ordered=ordered,
            )
        return sorted(out, key=lambda d: d.message_id)

    async def _claim_one(
        self,
        group_id: str,
        topic: str,
        consumer: str,
        limit: int,
        visibility_s: float,
        *,
        ordered: bool,
    ) -> list[Delivery]:
        # One rotation per group and topic: a counter shared across topics would give each backlogged topic a fixed
        # parity, and one-row claims would then always start at the same org there.
        turns: dict[tuple[str, str], int] = self.__dict__.setdefault("_rr_lanes", {})
        turn = turns[group_id, topic] = turns.get((group_id, topic), -1) + 1
        async with await self._write() as tx:
            if ordered:
                await tx.fetchval(_LOCK_ORDERED, group_id, topic)
            rows = await tx.fetch(
                _CLAIM_ORDERED if ordered else _CLAIM,
                group_id,
                [topic],
                limit,
                visibility_s,
                consumer,
                turn,
            )
        return [
            Delivery(
                r["topic"], r["message_id"], r["attempts"], r["value"], r["msg_key"], r["admission_ms"], r["admission_mac"],
                r["accepted_at"],
            )
            for r in rows
        ]

    async def next_due(self, group_id: str, topics: list[str]) -> float | None:
        async with (await self.rt.db()).runtime_uow() as tx:
            return await tx.fetchval(_NEXT_DUE, group_id, topics)

    async def ack(self, group_id: str, d: Delivery) -> bool:
        async with await self._write() as tx:
            acked = await self.ack_in(tx, group_id, d)
        if acked:
            self.finished(d)
        return acked

    async def ack_in(self, tx: Any, group_id: str, d: Delivery) -> bool:  # noqa: ANN401 - the unit of work
        """The ack as one statement of the caller's unit of work (the consumer inbox records the event in the same one). Once that has committed, the caller tells ``finished``."""
        return (await tx.execute(_ACK, group_id, d.topic, d.message_id, d.attempts)).endswith(" 1")

    def finished(self, d: Delivery) -> None:
        """An acknowledgement of ``d`` committed: the next sweep removes its message. Told before the commit, a sweep in between would find the delivery, keep the message and forget its id."""
        self._finished.append(d.message_id)

    async def admit(self, group_id: str, d: Delivery, admission_ms: int, admission_mac: str) -> bool:
        """Record that this claim opened its message. Applied only while the claim still stands, so a consumer that lost the row writes nothing."""
        async with await self._write() as tx:
            return (
                await tx.execute(_ADMIT, group_id, d.topic, d.message_id, d.attempts, admission_ms, admission_mac)
            ).endswith(" 1")

    async def nack(
        self, group_id: str, d: Delivery, delay_s: float, error: str = "", *, refund: bool = False, value: str | None = None,
        admission: tuple[int, str] | None = None,
    ) -> bool:
        """Make the delivery visible again after ``delay_s``. ``refund`` gives back the attempt the claim counted (queue time, not failure).

        ``value`` replaces the stored message in the same transaction: the same event, signed again, so a message that waits
        through many hand-backs does not outlive its envelope. It is applied only when this nack took effect.
        ``admission`` (stamp, MAC) renews the delivery's admission in the same statement; None leaves it as it was.
        """
        async with await self._write() as tx:
            nacked = (
                await tx.execute(
                    _NACK,
                    group_id,
                    d.topic,
                    d.message_id,
                    d.attempts,
                    stored_error(error),
                    delay_s,
                    1 if refund else 0,
                    admission[0] if admission else None,
                    admission[1] if admission else None,
                )
            ).endswith(" 1")
            if nacked and value is not None:
                await tx.execute(_REISSUE, d.message_id, value)
            return nacked

    async def dead(self, group_id: str, d: Delivery, error: str = "") -> bool:
        async with await self._write() as tx:
            return (
                await tx.execute(
                    _DEAD, group_id, d.topic, d.message_id, d.attempts, stored_error(error)
                )
            ).endswith(" 1")

    async def extend(
        self, group_id: str, held: list[Delivery], visibility_s: float
    ) -> None:
        if not held:
            return
        async with await self._write() as tx:
            await tx.execute(
                _EXTEND,
                group_id,
                [d.topic for d in held],
                [d.message_id for d in held],
                [d.attempts for d in held],
                visibility_s,
            )

    SWEEP_BATCH = 5000
    SWEEP_MAX_BATCHES = 40  # per call: bounds one tick; the next tick carries on
    FINISHED_MAX = 100_000  # acknowledged messages remembered between two sweeps; the search finds one that did not fit
    SEARCH_EVERY_S = 6 * 3600.0

    async def sweep(
        self,
        *,
        orphan_retention_s: float = 86400.0,
        dead_retention_s: float = 7 * 86400.0,
        ephemeral_stale_s: float = 600.0,
    ) -> None:
        """Drop stale ephemeral groups and, by their ids, the messages this queue acknowledged since its last sweep that no group still waits for.

        Old dead letters (counted from when they died) and finished messages nobody remembers (their consumer crashed, or their group was
        dropped) take a search that reads the whole backlog, so it runs in the first sweep and then every ``SEARCH_EVERY_S``. Each kind loops, one
        short transaction per batch, while batches come back full, so the sweep keeps up with a burst."""
        async with await self._write() as tx:
            await tx.execute(_SWEEP_GROUPS, ephemeral_stale_s)
        while self._finished:
            ids = [self._finished.popleft() for _ in range(min(len(self._finished), self.SWEEP_BATCH))]
            try:
                async with await self._write() as tx:
                    await tx.execute(_SWEEP_FINISHED, ids)
            except BaseException:
                self._finished.extend(ids)      # the next sweep tries them again
                raise
        if time.monotonic() < self._next_search:
            return
        self._next_search = time.monotonic() + self.SEARCH_EVERY_S
        done = False
        try:
            done = all([await self._sweep_batches(_SWEEP_DEAD, dead_retention_s), await self._sweep_batches(_SWEEP_MESSAGES, orphan_retention_s)])
        finally:
            if not done:      # it failed, or there is more than one sweep removes: the next one carries on
                self._next_search = 0.0

    async def _sweep_batches(self, sql: str, retention: float) -> bool:
        """False when there is more than one call removes."""
        for _ in range(self.SWEEP_MAX_BATCHES):
            async with await self._write() as tx:
                done = await tx.execute(sql, retention, self.SWEEP_BATCH)
            if int(done.rsplit(" ", 1)[-1]) < self.SWEEP_BATCH:
                return True
        return False

    async def sweep_durable(self, stale_s: float, *, dry_run: bool, limit: int = 100) -> list[tuple[str, str]]:
        """Drop durable groups nobody has read for ``stale_s`` seconds, with their deliveries, so the finished-message sweep can
        remove what only they held. Returns ``(topic, group_id)`` of each group dropped (or, with ``dry_run``, that would be).
        A group whose consumer comes back meanwhile is left alone: every statement re-checks ``seen_at``."""
        async with (await self.rt.db()).runtime_uow() as tx:
            stale = [(r["topic"], r["group_id"]) for r in await tx.fetch(_STALE_DURABLE, stale_s, limit)]
        if dry_run:
            return stale
        dropped: list[tuple[str, str]] = []
        for topic, group_id in stale:
            for _ in range(self.SWEEP_MAX_BATCHES):
                async with await self._write() as tx:
                    done = await tx.execute(_DROP_STALE_DELIVERIES, group_id, topic, stale_s, self.SWEEP_BATCH)
                if int(done.rsplit(" ", 1)[-1]) < self.SWEEP_BATCH:
                    break
            else:
                continue  # more deliveries than one call removes; the next call carries on
            async with await self._write() as tx:
                gone = (await tx.execute(_DROP_STALE_GROUP, group_id, topic, stale_s)).endswith(" 1")
                if gone:
                    await tx.execute(_DROP_GROUP_DELIVERIES, group_id, topic)
            if gone:
                dropped.append((topic, group_id))
        return dropped

    async def backlog(self, group_id: str, topics: list[str]) -> dict[str, int]:
        async with (await self.rt.db()).runtime_uow() as tx:
            return {
                r["status"]: r["n"] for r in await tx.fetch(_BACKLOG, group_id, topics)
            }

    async def has_dead(self, topic: str, key: str) -> bool:
        """Whether a delivery with this key ran out of attempts and is still held as dead (until the dead-letter sweep)."""
        async with (await self.rt.db()).runtime_uow() as tx:
            return bool(await tx.fetchval(_HAS_DEAD, topic, key))

    async def ping(self) -> None:
        async with (await self.rt.db()).runtime_uow() as tx:
            await tx.fetchval("/* pipeshub:queue.ping */ SELECT 1")

    async def topics(self) -> list[str]:
        async with (await self.rt.db()).runtime_uow() as tx:
            return [r["topic"] for r in await tx.fetch(_TOPICS)]


__all__ = ["Delivery", "PgQueue", "QUEUE_CHANNEL", "joined", "joined_to"]
