"""The capture feed on a real PostgreSQL: a ``(txid, seq)`` cursor below the snapshot's xmin never passes a change that commits late, the
writers' floor holds changes back, the cursor only moves forward, and only the import role may read the feed."""
from __future__ import annotations

import asyncio
import os
import time
import uuid
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.services.graph_db.capture.feed import PostgresChangeFeed

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# The xmin bound waits for every open transaction of the database, so the folder's other tests must not hold one meanwhile.
pytestmark = [pytest.mark.integration, pytest.mark.pg_table_lock]

ORG = uuid.uuid4().hex[:24]
POD = f"feedtest-{uuid.uuid4().hex[:8]}"
INTENT = ("INSERT INTO migration.graph_capture (org_id, epoch, pod, op, coll, key) VALUES ($1, 1, $2, 'N', 'records', $3) "
          "RETURNING txid, seq")


async def _admin() -> asyncpg.Connection:
    url = os.environ.get("PG_ADMIN_URL")
    if not url:
        pytest.skip("PG_ADMIN_URL is not set")
    return await asyncpg.connect(url)


@pytest.fixture
async def admin() -> AsyncIterator[asyncpg.Connection]:
    con = await _admin()
    yield con
    await con.execute("DELETE FROM migration.graph_capture WHERE pod = $1", POD)
    await con.execute("DELETE FROM migration.capture_marker WHERE pod = $1", POD)
    await con.execute("DELETE FROM migration.capture_heartbeat WHERE pod = $1", POD)
    await con.execute("DELETE FROM migration.capture_cursor WHERE consumer = $1", POD)
    await con.close()


@pytest.fixture
async def feed() -> AsyncIterator[PostgresChangeFeed]:
    con = await _admin()
    await con.execute("SET ROLE pipeshub_import")
    yield PostgresChangeFeed(con, consumer=POD)
    await con.close()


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
    await admin.execute("INSERT INTO migration.capture_heartbeat (pod, service, build, host, pid, epoch, floor_seq) "
                        "VALUES ($1, 'test', 'test', 'test', 1, 1, $2)", POD, sb)
    start = (xa - 1, 0)
    assert await _first(feed, start) == [(xa, sa, "a"), (xm, sm, None)]                          # b's write may still be running: the floor is at b
    changes = await feed.read(start, 100)
    assert changes[-1].intent.op == "C" and changes[-1].intent.coll == "files" and changes[-1].org_id is None
    await admin.execute("UPDATE migration.capture_heartbeat SET floor_seq = $2 WHERE pod = $1", POD, sb + 1)
    assert await _mine(feed, start) == [(xa, sa, "a"), (xm, sm, None), (xb, sb, "b")]
    assert [c.seq for c in [c async for c in feed.keys_since(start)] if c.txid >= xa] == [sa, sm, sb]


async def test_the_cursor_only_moves_forward(admin: asyncpg.Connection, feed: PostgresChangeFeed) -> None:
    assert await feed.acked() == (0, 0)
    await feed.ack((10, 5))
    await feed.ack((10, 4))
    await feed.ack((9, 99))
    assert await feed.acked() == (10, 5)
    await feed.ack((11, 1))
    assert await feed.acked() == (11, 1)


async def test_only_the_import_role_reads_the_feed(admin: asyncpg.Connection) -> None:
    con = await _admin()
    try:
        await con.execute("SET ROLE pipeshub_connectors")   # row security would show it its own org's intents only: a false "nothing"
        with pytest.raises(PermissionError):
            await PostgresChangeFeed(con).read((0, 0), 10)
    finally:
        await con.close()
