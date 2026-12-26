"""The PostgreSQL side of the rate bucket without a database: the clock, the backend choice, the order of the statements that
bound the lock wait, and what the engine writes. The same rules run on a real PostgreSQL in
``tests/integration/pg_runtime/test_rate_bucket_pg.py``."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from app.core.db.errors import LockTimeout
from app.services import pg_state
from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.pg_state import PgState

ROOT = Path(rb.__file__).parent
_NOW_CALL = re.compile(r"\bnow\s*\(\s*\)")


def _strip(text: str) -> str:
    text = re.sub(r'"""[\s\S]*?"""', "", text)
    return "\n".join(line.split("#")[0] for line in text.splitlines())


def test_the_now_check_catches_a_planted_now() -> None:
    """Control for the check below: a statement that reads ``now()`` is found."""
    assert _NOW_CALL.search(_strip("SELECT now()"))
    assert not _NOW_CALL.search(_strip("SELECT clock_timestamp()  # now() is stale"))


def test_no_now_in_the_rate_bucket_or_its_sql() -> None:
    """``now()`` is the transaction's start (measured 286 ms stale under contention); the clock is
    ``clock_timestamp()``, in the code and in every statement the engine sends."""
    for path in sorted(ROOT.glob("rate_bucket*.py")):
        assert not _NOW_CALL.search(_strip(path.read_text())), path.name
    assert "clock_timestamp()" in pg_state._CLOCK_US
    assert not _NOW_CALL.search(pg_state._CLOCK_US + pg_state._LOCK_TIMEOUT)


async def test_backend_choice(monkeypatch) -> None:
    """PostgreSQL state means ``PgEngine``, otherwise ``RedisEngine`` on the fleet Redis; the same selector the
    cross-process membership sequence uses."""
    from app.services.llm_gateway.fleet_redis import FleetRedis, bind_fleet_redis

    monkeypatch.setenv("REDIS_MODE", "postgres")
    assert isinstance(rb.default_engine(), rb.PgEngine)
    monkeypatch.setenv("REDIS_MODE", "standalone")
    bind_fleet_redis(None)
    with pytest.raises(rb.RateBucketStoreError):
        rb.default_engine()
    bind_fleet_redis(FleetRedis(lambda: None, "ns"))
    try:
        assert isinstance(rb.default_engine(), rb.RedisEngine)
    finally:
        bind_fleet_redis(None)


class _Tx:
    """A transaction that records every statement and serves ``platform.kv_entries`` from a dict."""

    def __init__(self, db: "_Db") -> None:
        self.db = db

    async def fetchval(self, sql: str, *args):  # noqa: ANN202
        self.db.statements.append(sql.split("*/")[0].strip("/* "))
        if "poollock" in sql:
            await asyncio.sleep(self.db.lock_delay_s)
            if self.db.lock_timeout:
                raise LockTimeout("canceling statement due to lock timeout")
            return None
        if "clockus" in sql:
            await asyncio.sleep(self.db.statement_delay_s)
            return self.db.now
        if "state.get" in sql:
            return self.db.kv.get(args[0])
        return None

    async def execute(self, sql: str, *args):  # noqa: ANN202
        self.db.statements.append(sql.split("*/")[0].strip("/* "))
        if "state.set" in sql:
            self.db.kv[args[0]] = args[1]
            self.db.writes.append(args[0])
        elif "state.delete" in sql:
            for k in args[0]:
                self.db.kv.pop(k, None)
                self.db.deletes.append(k)
        return "OK"

    async def fetch(self, sql: str, *args):  # noqa: ANN202
        self.db.statements.append(sql.split("*/")[0].strip("/* "))
        low, high = args[0], args[1]
        return [{"key": k, "v": v} for k, v in sorted(self.db.kv.items()) if low <= k < high]

    async def __aenter__(self) -> "_Tx":
        return self

    async def __aexit__(self, *exc) -> None:
        return None


class _Db:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.kv: dict[str, str] = {}
        self.writes: list[str] = []
        self.deletes: list[str] = []
        self.now = 1_700_000_000_000_000
        self.lock_timeout = False
        self.lock_delay_s = 0.0
        self.statement_delay_s = 0.0

    async def db(self) -> "_Db":
        return self

    def runtime_uow(self, *, write: bool = True) -> _Tx:
        return _Tx(self)


def _engine() -> tuple[rb.PgEngine, _Db]:
    db = _Db()
    return rb.PgEngine(PgState(runtime=db)), db  # type: ignore[arg-type]


KEY = rb.BucketKey("pgkey")


def _admit(limits: rb.RateLimits, member: str = "p0", **kw) -> dict[str, str]:
    return rb._args("ADMIT", limits, member=member, **{"cost_r": 1, "cost_t": 100, **kw})


async def test_lock_timeout_is_set_before_the_lock() -> None:
    """``set_config('lock_timeout', ...)`` is issued before the advisory lock, so the wait for the lock
    is the one that is bounded."""
    engine, db = _engine()
    await engine.call(KEY, _admit(rb.RateLimits(tpm=200_000)))
    names = [s.split()[0].split(":")[-1] for s in db.statements]
    assert names.index("state.locktimeout") < names.index("state.poollock") < names.index("state.clockus")


async def test_lock_timeout_reads_as_busy_not_as_a_store_error() -> None:
    """a lock timeout is BUSY with a retry of its own, never an exception (contention is not an outage)."""
    engine, db = _engine()
    db.lock_timeout = True
    reply = await engine.call(KEY, _admit(rb.RateLimits(tpm=200_000)))
    assert reply.code == ops.BUSY and reply.head[0] >= 200_000
    assert rb.METRICS["embed_rate_script_calls_lock_timeout"] >= 1


async def test_state_and_members_are_written_like_the_script() -> None:
    """The engine's rows: the state as JSON with a 15 minute expiry, a member row at most every 5 s, LEAVE deletes it."""
    engine, db = _engine()
    limits = rb.RateLimits(tpm=200_000)
    await engine.call(KEY, _admit(limits, "pod:p7"))
    state_key, member_key = f"state:emb:{KEY.pk}:s", f"state:emb:{KEY.pk}:m:pod:p7"
    assert state_key in db.kv and member_key in db.kv
    assert json.loads(db.kv[state_key])["lo_t"] == "200000"
    db.now += 2_000_000
    db.writes.clear()
    await engine.call(KEY, _admit(limits, "pod:p7"))
    assert member_key not in db.writes, "a member row is written at most once per 5 s"
    db.now += 4_000_000
    await engine.call(KEY, _admit(limits, "pod:p7"))
    assert member_key in db.writes
    members = await engine.call(KEY, rb._args("MEMBERS", limits, member="pod:p7"))
    assert members.head == (1, 1)
    await engine.call(KEY, rb._args("LEAVE", limits, member="pod:p7"))
    assert member_key in db.deletes


async def test_young_timestamps_write_no_row() -> None:
    """a BUSY or PAUSED reply whose only change is timestamps younger than 5 s commits read-only."""
    engine, db = _engine()
    limits = rb.RateLimits(tpm=60_000)
    for _ in range(3):
        await engine.call(KEY, _admit(limits, cost_t=100))  # builds a backlog
    big = rb._args("ADMIT", limits, member="p0", cost_r=1, cost_t=9000)
    await engine.call(KEY, big)
    db.writes.clear()
    db.now += 100_000
    reply = await engine.call(KEY, big)
    assert reply.code == ops.BUSY
    assert f"state:emb:{KEY.pk}:s" not in db.writes
    db.now += 6_000_000
    await engine.call(KEY, big)
    assert f"state:emb:{KEY.pk}:s" in db.writes, "timestamps older than 5 s are written"


def test_worth_writing_ignores_only_young_timestamp_changes() -> None:
    old = {"tt": "100", "lo_t_at": "1000000", "qa": "5"}
    busy = rb.Reply(ops.BUSY, (1,), False, 0, "", "")
    assert not rb._worth_writing(old, {**old, "lo_t_at": "1100000"}, busy, 5_000_000)
    assert rb._worth_writing(old, {**old, "lo_t_at": "9000000"}, busy, 5_000_000)
    assert rb._worth_writing(old, {**old, "tt": "101"}, busy, 5_000_000)
    assert rb._worth_writing(old, {**old, "lo_t_at": "1100000"}, rb.Reply(ops.OK, (0, 0), False, 0, "", ""), 5_000_000)


async def test_locked_orders_lock_timeout_before_the_lock_in_pg_state() -> None:
    """``PgState.locked(lock_timeout_ms=...)``: the setting is made first, as a transaction-local ``set_config`` with the
    milliseconds as text; without it no setting is issued."""
    db = _Db()
    async with PgState(runtime=db).locked("n", lock_timeout_ms=800):  # type: ignore[arg-type]
        pass
    assert [s.split(":")[-1] for s in db.statements] == ["state.locktimeout", "state.poollock"]
    db2 = _Db()
    async with PgState(runtime=db2).locked("n"):  # type: ignore[arg-type]
        pass
    assert [s.split(":")[-1] for s in db2.statements] == ["state.poollock"]


async def test_negative_lock_order_in_pg_state(monkeypatch) -> None:
    """a ``locked`` that sets the timeout after taking the lock fails the statement-order check."""
    import contextlib

    @contextlib.asynccontextmanager
    async def wrong_order(self, lock_name, *, lock_timeout_ms=None):  # noqa: ANN202
        async with await self._tx() as tx:
            await tx.fetchval(pg_state._POOL_LOCK, lock_name)
            if lock_timeout_ms is not None:
                await tx.fetchval(pg_state._LOCK_TIMEOUT, str(int(lock_timeout_ms)))
            yield pg_state.LockedTx(tx)

    monkeypatch.setattr(PgState, "locked", wrong_order)
    engine, db = _engine()
    await engine.call(KEY, _admit(rb.RateLimits(tpm=200_000)))
    names = [s.split()[0].split(":")[-1] for s in db.statements]
    assert names.index("state.locktimeout") > names.index("state.poollock"), "the broken order is what this control builds"


async def test_a_lock_granted_late_is_still_served_not_a_store_error(monkeypatch) -> None:
    """the call's own budget starts after the lock wait: a lock granted after longer than that budget but within the lock
    timeout still gets its statements run and answers, instead of raising TimeoutError (an outage) for contention."""
    monkeypatch.setattr(rb, "PG_LOCK_TIMEOUT_MS", 300)
    db = _Db()
    engine = rb.PgEngine(PgState(runtime=db), timeout_s=0.2)  # type: ignore[arg-type]
    db.lock_delay_s = 0.35
    reply = await engine.call(KEY, _admit(rb.RateLimits(tpm=200_000)))
    assert reply.code == ops.OK


async def test_negative_a_single_budget_around_the_lock_wait_raises(monkeypatch) -> None:
    """control: with one budget around lock wait and work, the same late grant is a TimeoutError."""
    monkeypatch.setattr(rb, "PG_LOCK_TIMEOUT_MS", 0)
    db = _Db()
    engine = rb.PgEngine(PgState(runtime=db), timeout_s=0.2)  # type: ignore[arg-type]
    db.lock_delay_s = 0.35
    with pytest.raises(asyncio.TimeoutError):
        await engine.call(KEY, _admit(rb.RateLimits(tpm=200_000)))


def test_the_lock_wait_is_a_fixed_fraction_of_the_call_budget() -> None:
    """The lock timeout stays at or below 80% of the call budget, so a BUSY answer for a held lock always fits inside it."""
    assert rb.PG_LOCK_TIMEOUT_MS / 1000.0 <= 0.8 * rb.STORE_CALL_TIMEOUT_S


async def test_a_lock_granted_late_still_gets_the_whole_call_budget_for_its_statements(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lock wait (bounded by the lock timeout) is not taken out of the budget the statements get: a lock granted just
    under the timeout, then statements that use most of the budget, is an OK answer and not a TimeoutError."""
    monkeypatch.setattr(rb, "PG_LOCK_TIMEOUT_MS", 100)
    db = _Db()
    engine = rb.PgEngine(PgState(runtime=db), timeout_s=0.25)  # type: ignore[arg-type]
    db.lock_delay_s, db.statement_delay_s = 0.09, 0.2  # 0.29 s in all: over the budget alone, inside budget plus lock wait
    reply = await engine.call(KEY, _admit(rb.RateLimits(tpm=200_000)))
    assert reply.code == ops.OK
