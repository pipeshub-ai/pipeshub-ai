"""The capture feed on a real PostgreSQL: a ``(txid, seq)`` cursor below the snapshot's xmin never passes a change that commits late, the
floor of every writer still on its lease holds changes back, the cursor of an epoch only moves forward and only while that epoch is armed,
and only the import role may read the feed."""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.services.graph_db.capture.feed import PostgresChangeFeed
from app.services.graph_db.capture.ports import FeedHeldBack, StaleEpoch

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# The xmin bound waits for every open transaction of the database, so the folder's other tests must not hold one meanwhile.
pytestmark = [pytest.mark.integration, pytest.mark.pg_table_lock]

ORG = uuid.uuid4().hex[:24]
POD = f"feedtest-{uuid.uuid4().hex[:8]}"
LEASE = 60.0
HEARTBEAT = ("INSERT INTO migration.capture_heartbeat (pod, service, build, host, pid, epoch, floor_seq) "
             "VALUES ($1, 'test', 'test', 'test', 1, 1, $2)")
STALE_HEARTBEAT = ("INSERT INTO migration.capture_heartbeat (pod, service, build, host, pid, epoch, floor_seq, seen_at) "
                   "VALUES ($1, 'test', 'test', 'test', 1, 1, $2, now() - interval '1 hour')")       # older than LEASE
INTENT = ("INSERT INTO migration.graph_capture (org_id, epoch, pod, op, coll, key) VALUES ($1, 1, $2, 'N', 'records', $3) "
          "RETURNING txid, seq")


async def _admin() -> asyncpg.Connection:
    url = os.environ.get("PG_ADMIN_URL")
    if not url:
        pytest.skip("PG_ADMIN_URL is not set")
    return await asyncpg.connect(url)


@pytest.fixture
async def admin() -> AsyncIterator[asyncpg.Connection]:
    """The admin login, with capture armed at epoch 1 (an intent or marker is recorded only then) until the test ends."""
    con = await _admin()
    await con.execute("UPDATE migration.capture_control SET state = 'armed', epoch = 1")
    try:
        yield con
    finally:
        if con.is_in_transaction():    # a failed assertion left a test's transaction open: the reset must not be rolled back with it
            await con.execute("ROLLBACK")
        await con.execute("UPDATE migration.capture_control SET state = 'off', epoch = 0")    # the database is shared: as the migration left it
        await con.execute("DELETE FROM migration.graph_capture WHERE pod = $1", POD)
        await con.execute("DELETE FROM migration.capture_marker WHERE pod = $1", POD)
        await con.execute("DELETE FROM migration.capture_heartbeat WHERE pod = $1", POD)
        await con.execute("DELETE FROM migration.capture_cursor WHERE consumer = $1", POD)
        await con.close()


@pytest.fixture
async def feed() -> AsyncIterator[PostgresChangeFeed]:
    """Reads as the import role; the cursor is written as the migrate role."""
    con, cursor = await _admin(), await _admin()
    await con.execute("SET ROLE pipeshub_import")
    await cursor.execute("SET ROLE pipeshub_migrate")
    yield PostgresChangeFeed(con, cursor, 1, LEASE, consumer=POD)
    await con.close()
    await cursor.close()


async def _mine(feed: PostgresChangeFeed, after: tuple[int, int]) -> list[tuple[int, int, str | None]]:
    return [(c.txid, c.seq, c.intent.key) for c in await feed.read(after, 100) if c.org_id in (ORG, None) and c.txid >= after[0]]


async def _first(feed: PostgresChangeFeed, after: tuple[int, int]) -> list[tuple[int, int, str | None]]:
    """What the feed first hands out after ``after``: a transaction another session opened meanwhile (autovacuum) holds xmin back a moment."""
    deadline = time.monotonic() + 10
    while not (seen := await _mine(feed, after)) and time.monotonic() < deadline:  # noqa: ASYNC110 -- the change is in another session
        await asyncio.sleep(0.05)
    return seen


async def test_a_change_that_commits_after_a_later_one_is_still_read(admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    t2 = await _admin()
    try:
        early = t2.transaction()
        await early.start()
        x2 = int(await t2.fetchval("SELECT pg_current_xact_id()::text"))  # T2 holds the older transaction id
        t1 = admin.transaction()
        await t1.start()
        x1, s10 = await admin.fetchrow(INTENT, ORG, POD, "k10")             # T1 takes the lower position and stays open
        x2_row, s11 = await t2.fetchrow(INTENT, ORG, POD, "k11")
        await early.commit()
        assert (x2_row, x2 < x1, s10 < s11) == (x2, True, True)

        assert await _first(feed, (x2, 0)) == [(x2, s11, "k11")]                                   # T1's row is not visible yet, and nothing below xmin passed it
        cursor = (x2, s11)
        await t1.commit()
        assert await _first(feed, cursor) == [(x1, s10, "k10")]                                   # a seq cursor at 11 would never return seq 10
    finally:
        await t2.close()


async def test_a_change_of_a_later_transaction_waits_for_an_older_one_still_open(admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    other = await _admin()
    try:
        t1 = other.transaction()
        await t1.start()
        x1, s1 = await other.fetchrow(INTENT, ORG, POD, "old")
        x2, s2 = await admin.fetchrow(INTENT, ORG, POD, "new")
        assert x1 < x2
        assert await _mine(feed, (x1 - 1, 0)) == []                        # handing out x2 would move the cursor past x1 for good
        await t1.commit()
        assert await _first(feed, (x1 - 1, 0)) == [(x1, s1, "old"), (x2, s2, "new")]
    finally:
        await other.close()


async def test_changes_at_or_above_the_writers_floor_are_held_back(admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    xa, sa = await admin.fetchrow(INTENT, ORG, POD, "a")
    xm, sm = await admin.fetchrow("INSERT INTO migration.capture_marker (epoch, pod, coll, reason) VALUES (1, $1, 'files', 'bypass') "
                                  "RETURNING txid, seq", POD)
    xb, sb = await admin.fetchrow(INTENT, ORG, POD, "b")
    await admin.execute(HEARTBEAT, POD, sb)
    start = (xa - 1, 0)
    assert await _first(feed, start) == [(xa, sa, "a"), (xm, sm, None)]                          # b's write may still be running: the floor is at b
    changes = await feed.read(start, 100)
    assert changes[-1].intent.op == "C" and changes[-1].intent.coll == "files" and changes[-1].org_id is None
    await admin.execute("UPDATE migration.capture_heartbeat SET floor_seq = $2 WHERE pod = $1", POD, sb + 1)
    assert await _mine(feed, start) == [(xa, sa, "a"), (xm, sm, None), (xb, sb, "b")]
    assert [c.seq for c in [c async for c in feed.keys_since(start, (xb, sb))] if c.txid >= xa] == [sa, sm, sb]


async def test_an_intent_committed_after_an_idle_writers_heartbeat_is_held(admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    next_seen = await admin.fetchval("SELECT last_value + is_called::int FROM migration.capture_seq")
    await admin.execute(HEARTBEAT, POD, next_seen)       # an idle writer publishes the next position it can be given, never "none"
    x, s = await admin.fetchrow(INTENT, ORG, POD, "late")  # it then starts a write: the intent commits, the source write has not landed
    assert s >= next_seen
    assert await _mine(feed, (x - 1, 0)) == []
    await admin.execute("UPDATE migration.capture_heartbeat SET floor_seq = $2 WHERE pod = $1", POD, s + 1)
    assert await _first(feed, (x - 1, 0)) == [(x, s, "late")]


async def test_the_feed_stops_at_the_first_held_row_and_never_reads_past_it(admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    held = await _admin()
    try:
        t = held.transaction()
        await t.start()
        xh = int(await held.fetchval("SELECT pg_current_xact_id()::text"))  # the held write's transaction is the older one
        xl, sl = await admin.fetchrow(INTENT, ORG, POD, "low")             # a later transaction takes the lower position
        _, sh = await held.fetchrow(INTENT, ORG, POD, "high")
        await t.commit()
        assert (xh < xl, sl < sh) == (True, True)
        await admin.execute(HEARTBEAT, POD, sh)                           # the older transaction's write has not landed
        start = (xh - 1, 0)
        assert await _first(feed, start) == []  # handing out "low" alone would move the cursor past "high" for good
        await admin.execute("UPDATE migration.capture_heartbeat SET floor_seq = $2 WHERE pod = $1", POD, sh + 1)
        assert await _mine(feed, start) == [(xh, sh, "high"), (xl, sl, "low")]
    finally:
        await held.close()


async def test_an_expired_heartbeat_no_longer_holds_the_feed(admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    xa, sa = await admin.fetchrow(INTENT, ORG, POD, "a")
    await admin.execute(STALE_HEARTBEAT, POD, sa)   # a writer gone for longer than the lease: no service may delete its row, and it stays
    assert await _first(feed, (xa - 1, 0)) == [(xa, sa, "a")]


async def test_a_predecessors_low_floor_holds_the_feed_while_its_lease_runs_whatever_its_replacement_reports(
        admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    xa, sa = await admin.fetchrow(INTENT, ORG, POD, "a")
    await admin.execute(HEARTBEAT, POD, sa)           # the predecessor's write of "a" may still be running
    await admin.execute(HEARTBEAT, POD, sa + 1000)    # its replacement, under the same pod name, adds a row of its own
    assert await admin.fetchval("SELECT count(*) FROM migration.capture_heartbeat WHERE pod = $1", POD) == 2
    assert await _mine(feed, (xa - 1, 0)) == []


async def test_keys_since_says_when_it_could_not_reach_the_point_asked_for(admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    xa, sa = await admin.fetchrow(INTENT, ORG, POD, "a")
    xb, sb = await admin.fetchrow(INTENT, ORG, POD, "b")
    await admin.execute(HEARTBEAT, POD, sb)
    start = (xa - 1, 0)
    changes = feed.keys_since(start, (xb, sb))
    assert (await anext(changes)).seq == sa
    with pytest.raises(FeedHeldBack) as held:                             # b's write may still be running
        await anext(changes)
    assert held.value.stopped_at == (xa, sa)
    await admin.execute("UPDATE migration.capture_heartbeat SET floor_seq = $2 WHERE pod = $1", POD, sb + 1)
    open_tx = await _admin()
    try:
        t = open_tx.transaction()
        await t.start()
        xo = int(await open_tx.fetchval("SELECT pg_current_xact_id()::text"))
        with pytest.raises(FeedHeldBack):                                   # a transaction at or below the point asked for is still open
            async for _ in feed.keys_since(start, (xo, 0)):
                pass
        await t.rollback()
    finally:
        await open_tx.close()
    deadline = time.monotonic() + 10
    while True:
        try:
            assert [c.seq async for c in feed.keys_since(start, (xb, sb)) if c.txid >= xa] == [sa, sb]
            break
        except FeedHeldBack:  # another session's transaction (autovacuum) held xmin a moment
            if time.monotonic() > deadline:
                raise
            await asyncio.sleep(0.05)


async def test_the_cursor_only_moves_forward(admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    assert await feed.acked() == (0, 0)
    await feed.ack((10, 5))
    await feed.ack((10, 4))
    await feed.ack((9, 99))
    assert await feed.acked() == (10, 5)
    await feed.ack((11, 1))
    assert await feed.acked() == (11, 1)


async def test_an_ack_for_an_epoch_that_is_not_the_armed_one_moves_nothing_and_raises(admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    await feed.ack((10, 5))
    earlier = PostgresChangeFeed(feed.db, feed.cursor_db, 2, LEASE, consumer=POD)     # a copy started for another epoch
    with pytest.raises(StaleEpoch):
        await earlier.ack((20, 1))
    assert await earlier.acked() == (0, 0)            # a cursor row belongs to one epoch
    assert await feed.acked() == (10, 5)
    await admin.execute("UPDATE migration.capture_control SET state = 'retired'")
    with pytest.raises(StaleEpoch):
        await feed.ack((11, 1))
    assert await feed.acked() == (10, 5)


async def test_the_feed_reads_only_the_changes_of_its_epoch(admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    await admin.execute("UPDATE migration.capture_control SET epoch = 2")
    x2, _ = await admin.fetchrow(INTENT.replace("($1, 1,", "($1, 2,"), ORG, POD, "two")
    await admin.execute("INSERT INTO migration.capture_marker (epoch, pod, coll, reason) VALUES (2, $1, 'files', 'bypass')", POD)
    await admin.execute("UPDATE migration.capture_control SET epoch = 1")
    x1, s1 = await admin.fetchrow(INTENT, ORG, POD, "one")
    assert await _first(feed, (x2 - 1, 0)) == [(x1, s1, "one")]


async def test_only_the_import_role_reads_the_feed(admin: asyncpg.Connection) -> None:
    con = await _admin()
    try:
        await con.execute("SET ROLE pipeshub_connectors")   # row security would show it its own org's intents only: a false "nothing"
        with pytest.raises(PermissionError):
            await PostgresChangeFeed(con, con, 1, LEASE).read((0, 0), 10)
    finally:
        await con.close()
