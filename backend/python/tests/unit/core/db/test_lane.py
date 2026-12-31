"""A finished read's open transaction goes to the next unit (app.core.db.lane, KernelDB._open)."""
from __future__ import annotations

import asyncio
import contextvars
import functools
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import asyncpg
import pytest

from app.core.db import ConnectionLost, DbConfig, KernelDB, PoolTimeout, lane, uow
from app.core.org_context import for_org
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Coroutine, Iterator

A, B = "a" * 24, "b" * 24


class _Con:
    """One pooled connection: ``log`` is what it sent, in order, with what the pool did with it."""

    def __init__(self, log: list[str], name: str) -> None:
        self.log, self.name, self.closed = log, name, False

    def _say(self, sql: str) -> None:
        self._alive()
        self.log.append(f"{self.name} {sql}")

    def _alive(self) -> None:
        if self.closed:      # asyncpg takes a connection that died back at once: every call on it raises from then on, ``is_closed`` too
            raise asyncpg.InterfaceError("cannot call Connection.is_closed(): connection has been released back to the pool")

    def is_closed(self) -> bool:
        self._alive()
        return False

    def is_in_transaction(self) -> bool:
        return True

    def terminate(self) -> None:
        self._say("terminate")
        self.closed = True

    def transaction(self, **_: object) -> _Txn:
        self._alive()
        return _Txn(self)

    async def execute(self, sql: str, *_: object) -> None:
        begin = [part for part in sql.split("; ") if part.startswith(("COMMIT", "BEGIN", "ROLLBACK"))]
        self._say("+".join(p.split()[0] for p in begin) or sql)
        await asyncio.sleep(0)

    async def fetchval(self, sql: str, *_: object) -> int:
        self._say(sql)
        await asyncio.sleep(0)
        if "fail" in sql:
            raise ValueError("no such thing")
        return 1

    async def fetchrow(self, sql: str, *_: object) -> dict:
        self._say("prologue")
        return {"r": "none", "started": None}


class _Txn:
    def __init__(self, con: _Con) -> None:
        self.con = con

    async def start(self) -> None:
        self.con._say("write BEGIN")

    async def commit(self) -> None:
        self.con._say("write COMMIT")

    async def rollback(self) -> None:
        self.con._say("write ROLLBACK")


class _Pool:
    """asyncpg's pool as far as the lane uses it."""

    def __init__(self, size: int) -> None:
        self.log: list[str] = []
        self.size, self.out = size, set()
        self.asked, self.opening_s = 0, 0.0
        self.free = asyncio.LifoQueue()
        for i in range(size, 0, -1):
            self.free.put_nowait(_Con(self.log, f"c{i}"))

    def get_size(self) -> int:
        return self.size

    def get_max_size(self) -> int:
        return self.size

    def get_idle_size(self) -> int:
        return self.free.qsize()

    async def acquire(self, *, timeout: float) -> _Con:
        self.asked += 1
        async with asyncio.timeout(timeout):
            con = await self.free.get()
            if self.opening_s:
                await asyncio.sleep(self.opening_s)
        self.out.add(con)
        return con

    async def release(self, con: _Con) -> None:
        if con.closed:
            return
        self.out.remove(con)
        con._say("release")
        self.free.put_nowait(con)

    def lose(self, con: _Con) -> None:
        """The server or the pooler closed it: its place is free again, for a new connection."""
        con.closed = True
        self.out.remove(con)
        self.free.put_nowait(_Con(self.log, con.name + "'"))


@pytest.fixture(autouse=True)
def _short_times(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(lane, "LINGER_S", 0.02)
    monkeypatch.setattr(lane, "KEEP_S", 60.0)      # a machine that stalls does not end a test's transaction
    yield


def _db(size: int = 2) -> tuple[KernelDB, _Pool]:
    db, pool = KernelDB(DbConfig(service="query", dsn="postgresql://x@h/db")), _Pool(size)
    db._pool, db._home_loop = pool, asyncio.get_running_loop()  # type: ignore[assignment]
    db._lane = lane.Lane(pool, functools.partial(db._end_later, pool), functools.partial(db._acquire, pool))  # type: ignore[arg-type]
    return db, pool


async def _read(db: KernelDB, sql: str = "SELECT 1", **opts: object) -> None:
    async with db.uow(**opts) as tx:  # type: ignore[arg-type]
        await tx.fetchval(sql)


def _other(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    """A task of its own, as another request's is: not inside the unit the test has open."""
    ctx = contextvars.copy_context()
    ctx.run(uow._current_tx.set, None)
    return asyncio.create_task(coro, context=ctx)


async def _none_idle(db: KernelDB) -> None:
    while db._lane._idle:  # noqa: ASYNC110 - the lane has no event for it
        await asyncio.sleep(0.001)


async def _over(db: KernelDB) -> None:
    await settle(_none_idle(db))
    await asyncio.gather(*db._ending)


async def test_the_next_read_of_the_same_request_goes_on_in_the_transaction_and_it_is_ended_once() -> None:
    db, pool = _db()
    with for_org(A, job="t"):
        await _read(db)
        await _read(db, "SELECT 2")
    assert pool.log == ["c1 BEGIN", "c1 SELECT 1", "c1 SELECT 2"]
    await _over(db)
    assert pool.log[3:] == ["c1 COMMIT", "c1 release"]
    assert not pool.out


async def test_another_org_never_goes_on_in_it_but_ends_it_in_its_own_begin() -> None:
    db, pool = _db()
    with for_org(A, job="t"):
        await _read(db)
    with for_org(B, job="t"):
        await _read(db, "SELECT 2")
    assert pool.log == ["c1 BEGIN", "c1 SELECT 1", "c1 COMMIT+BEGIN", "c1 SELECT 2"]


@pytest.mark.parametrize("opts", [{"isolation": "repeatable_read"}, {"generic_plan": True}, {"custom_plan": True}, {"settings": {"enable_sort": "off"}}])
async def test_a_unit_that_starts_otherwise_begins_its_own_transaction(opts: dict) -> None:
    db, pool = _db()
    with for_org(A, job="t"):
        await _read(db)
        await _read(db, **opts)
        await _read(db)
    begun = [x for x in pool.log if "BEGIN" in x]
    assert begun == ["c1 BEGIN", "c1 COMMIT+BEGIN", "c1 COMMIT+BEGIN"]


async def test_a_snapshot_is_never_shared() -> None:
    db, pool = _db()
    with for_org(A, job="t"):
        await _read(db, isolation="repeatable_read")
        await _read(db, isolation="repeatable_read")
    assert [x for x in pool.log if "BEGIN" in x] == ["c1 BEGIN", "c1 COMMIT+BEGIN"]


@pytest.mark.parametrize("sql", ["SELECT set_config('enable_sort', 'off', true)", "SELECT pg_advisory_xact_lock(1)"])
async def test_a_transaction_in_which_something_was_changed_is_not_shared(sql: str) -> None:
    db, pool = _db()
    with for_org(A, job="t"):
        await _read(db, sql)
        await _read(db)
    assert [x for x in pool.log if "BEGIN" in x] == ["c1 BEGIN", "c1 COMMIT+BEGIN"]


async def test_nor_one_with_a_savepoint() -> None:
    db, pool = _db()
    with for_org(A, job="t"):
        async with db.uow() as tx, tx.savepoint("s", discard=True):
            await tx.fetchval("SELECT 1")
        await _read(db)
    assert [x for x in pool.log if "BEGIN" in x] == ["c1 BEGIN", "c1 COMMIT+BEGIN"]


async def test_a_write_unit_ends_it_first() -> None:
    db, pool = _db()
    with for_org(A, job="t"):
        await _read(db)
        async with db.uow(write=True) as tx:
            await tx.fetchval("SELECT 2")
    assert pool.log[2:5] == ["c1 COMMIT", "c1 write BEGIN", "c1 prologue"]
    assert pool.log[-2:] == ["c1 write COMMIT", "c1 release"]


async def test_a_unit_that_failed_is_rolled_back_and_its_connection_given_back() -> None:
    db, pool = _db()
    with for_org(A, job="t"):
        with pytest.raises(ValueError, match="no such thing"):
            await _read(db, "SELECT fail")
        assert pool.log == ["c1 BEGIN", "c1 SELECT fail", "c1 ROLLBACK", "c1 release"]
        await _read(db)
    assert pool.log[4] == "c1 BEGIN"


async def test_units_that_wait_get_the_connection_directly_in_order() -> None:
    db, pool = _db(1)
    order: list[int] = []

    async def one(i: int) -> None:
        with for_org(A if i % 2 else B, job="t"):
            async with db.uow() as tx:
                order.append(i)
                await tx.fetchval(f"SELECT {i}")

    await asyncio.gather(*(one(i) for i in range(4)))
    assert order == [0, 1, 2, 3]
    assert "c1 release" not in pool.log
    assert [x for x in pool.log if "BEGIN" in x] == ["c1 BEGIN"] + ["c1 COMMIT+BEGIN"] * 3
    await _over(db)
    assert pool.log[-2:] == ["c1 COMMIT", "c1 release"]


async def test_a_busy_connection_goes_back_to_the_pool_after_a_while_and_wakes_who_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane, "KEEP_S", -1.0)
    db, pool = _db(1)
    with for_org(A, job="t"):
        await asyncio.gather(*(_read(db, f"SELECT {i}") for i in range(3)))
    await _over(db)
    assert pool.log.count("c1 release") == 3
    assert [x for x in pool.log if "BEGIN" in x] == ["c1 BEGIN"] * 3


async def test_while_the_event_loop_is_behind_it_waits_longer_for_the_next_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lane, "LINGER_S", 0.001)
    monkeypatch.setattr(lane, "BUSY_LINGER_S", 0.2)
    db, pool = _db(1)

    async def busy_turns() -> None:
        for _ in range(4):
            time.sleep(0.01)
            await asyncio.sleep(0)

    with for_org(A, job="t"):
        await _read(db)
        await busy_turns()
        await _read(db, "SELECT 2")
        assert pool.log == ["c1 BEGIN", "c1 SELECT 1", "c1 SELECT 2"]
        monkeypatch.setattr(lane, "BUSY_LINGER_S", 0.02)
        await busy_turns()
        assert not db._lane._idle, "no longer than that, however far behind it is"
        monkeypatch.setattr(lane, "BUSY_LINGER_S", 60.0)
        await _read(db)
        await settle(_none_idle(db))      # ended at the first turn that is on time


async def test_a_wait_that_times_out_or_is_cancelled_takes_nothing_with_it() -> None:
    db, pool = _db(1)
    with for_org(A, job="t"):
        async with db.uow():
            with pytest.raises(PoolTimeout):
                await _other(_read(db, pool_wait_ms=10))
            waits = _other(_read(db))
            await asyncio.sleep(0)
            waits.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waits
        await _read(db, "SELECT 2")
    await _over(db)
    assert not pool.out
    assert pool.free.qsize() == 1


async def test_a_unit_cancelled_as_it_gets_the_connection_passes_it_on() -> None:
    db, pool = _db(1)
    with for_org(A, job="t"):
        first = db.uow()
        await first.__aenter__()
        got, last = _other(_read(db, "SELECT 1")), _other(_read(db, "SELECT 2"))
        await asyncio.sleep(0)
        await first.__aexit__(None, None, None)      # the connection is on its way to ``got``
        got.cancel()
        with pytest.raises(asyncio.CancelledError):
            await got
        await last
    assert "c1 SELECT 2" in pool.log
    await _over(db)
    assert not pool.out


async def test_a_connection_that_died_while_it_waited_is_replaced() -> None:
    db, pool = _db(1)
    with for_org(A, job="t"):
        await _read(db)
        pool.lose(db._lane._idle[0].con)  # type: ignore[union-attr]
        await _read(db, "SELECT 2")
    assert pool.log == ["c1 BEGIN", "c1 SELECT 1", "c1' BEGIN", "c1' SELECT 2"]


async def test_a_connection_lost_as_its_unit_ends_does_not_stop_who_waits_or_comes_later() -> None:
    db, pool = _db(1)
    with for_org(A, job="t"):
        async with db.uow() as tx:
            waits = _other(_read(db, "SELECT 2", pool_wait_ms=500))
            await tx.fetchval("SELECT 1")
            pool.lose(tx._con)      # its rows are read: the unit still ends well
        await waits
        await _over(db)
        await _read(db, "SELECT 3", pool_wait_ms=500)
    assert [x for x in pool.log if "SELECT" in x] == ["c1 SELECT 1", "c1' SELECT 2", "c1' SELECT 3"]


@pytest.mark.parametrize("write", [False, True])
async def test_a_connection_lost_on_its_way_to_a_waiting_unit_is_replaced(write: bool) -> None:
    db, pool = _db(1)
    with for_org(A, job="t"):
        first = db.uow()
        tx = await first.__aenter__()
        waits = _other(_read(db, "SELECT 2", write=write, pool_wait_ms=500))
        await asyncio.sleep(0)
        await first.__aexit__(None, None, None)
        pool.lose(tx._con)
        await waits
        await _over(db)
        await _read(db, "SELECT 3", pool_wait_ms=500)
    assert [x for x in pool.log if "SELECT" in x and "now()" not in x] == ["c1' SELECT 2", "c1' SELECT 3"]


async def test_units_that_find_every_connection_still_being_opened_wait_for_the_first_that_is_free() -> None:
    db, pool = _db(2)
    pool.opening_s = 0.01
    with for_org(A, job="t"):
        await asyncio.gather(*(_read(db, f"SELECT {i}") for i in range(6)))
    assert pool.asked == 2
    await _over(db)
    assert not pool.out
    assert db._lane._out == 0  # type: ignore[union-attr]


@pytest.mark.parametrize("opens", [True, False])
async def test_a_silent_connection_keeps_its_units_place_while_it_is_replaced(opens: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    db, pool = _db(1)
    monkeypatch.setattr(uow, "went_silent", AsyncMock(side_effect=[True, False]))
    acquire = pool.acquire
    pool.free.put_nowait(_Con(pool.log, "c2"))
    pool.acquire = AsyncMock(side_effect=[await acquire(timeout=1), await acquire(timeout=1) if opens else OSError(111, "refused")])  # type: ignore[method-assign]
    places = db._lane
    with for_org(A, job="t"):
        if opens:
            async with db.uow() as tx:
                await tx.fetchval("SELECT 1")
                assert places._out == 1  # type: ignore[union-attr]
        else:
            with pytest.raises(ConnectionLost):
                await _read(db)
    await _over(db)
    assert places._out == 0  # type: ignore[union-attr]


async def test_a_connection_that_cannot_be_opened_lets_the_next_unit_try() -> None:
    db, pool = _db(1)
    opened, pool.acquire = pool.acquire, AsyncMock(side_effect=OSError(111, "refused"))  # type: ignore[method-assign]
    with for_org(A, job="t"):
        with pytest.raises(ConnectionLost):
            await _read(db)
        pool.acquire = opened  # type: ignore[method-assign]
        await _read(db, pool_wait_ms=500)
    assert "c1 SELECT 1" in pool.log


@pytest.mark.parametrize(("service", "hands_on"), [("query", True), ("connectors", False), ("kv", False)])
async def test_only_the_query_service_hands_transactions_on(service: str, hands_on: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    # The key-value login has two server connections for all services: a transaction left open there keeps the others waiting.
    db, seen = KernelDB(DbConfig(service=service, dsn="postgresql://x@h/db")), []
    monkeypatch.setattr(uow, "create_pool", AsyncMock(return_value=MagicMock(close=AsyncMock())))
    monkeypatch.setattr(uow, "login_check", MagicMock(run=AsyncMock()))
    monkeypatch.setattr(db, "_open", lambda *_, **__: seen.append(db._lane is not None) or 1 / 0)
    with pytest.raises(ZeroDivisionError):
        await db.start()
    assert seen == [hands_on]


async def test_close_ends_what_is_left_open_and_sends_who_waits_to_the_pool() -> None:
    db, pool = _db()
    with for_org(A, job="t"):
        await _read(db)
    the_lane = db._lane
    the_lane.close()  # type: ignore[union-attr]
    await asyncio.gather(*db._ending)
    assert pool.log[-2:] == ["c1 COMMIT", "c1 release"]
    assert not pool.out

    db, pool = _db(1)
    with for_org(A, job="t"):
        async with db.uow():
            waits = _other(_read(db, "SELECT 2"))
            await asyncio.sleep(0)
            db._lane.close()  # type: ignore[union-attr]
        await waits
    assert "c1 SELECT 2" in pool.log
