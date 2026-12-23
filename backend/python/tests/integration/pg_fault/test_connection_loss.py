"""A lost or silent connection to PostgreSQL or to PgBouncer fails a unit of work within a known bound, never hangs it, and the pool serves
again once the path is back.

Toxiproxy (``toxiproxy`` in conftest.py) sits in front of the server or of the pooler. The faults: the peer resets each connection
(``reset_peer``), the proxy goes down (open connections closed, new ones refused), the path goes silent (``timeout`` 0: nothing passes and
nothing closes, as a connection whose packets are dropped), and the path is slow (``latency``). Units of the query class (a 5 s statement
budget) run through each. A silent path fails within the class's reply bound (``TimeoutClass.reply_ms``); a slow one that answers within
its statement budget still succeeds, so the bound is not shorter than the work it bounds.
"""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

import pytest

from app.core.db import ConnectionLost, DbConfig, KernelDB, PoolTimeout
from app.core.db.config import TIMEOUT_CLASSES
from app.core.org_context import OrgContext, bind
from tests.integration.pg_fault.load import until

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from tests.integration.db.conftest import Env
    from tests.integration.pg_fault.conftest import Toxiproxy

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]
ORG = "c0" * 12
REPLY_S = TIMEOUT_CLASSES["query"].reply_ms / 1000
HUNG_S = REPLY_S + 45       # the test's own cap: a unit still waiting by then hangs
FAST_S = 3.0                # a refused or reset connection is reported at once


def _org() -> object:
    return bind(OrgContext(ORG, None, "job", "job:pg-fault", "conn-loss"))


async def _select(db: KernelDB, sql: str = "SELECT 1") -> object:
    with _org():
        async with db.uow() as tx:
            return await tx.fetchval(sql)


async def _fails(work: object) -> tuple[BaseException, float]:
    """The error ``work`` raised and how long it took; a hang past HUNG_S fails the test with the time it waited."""
    t0 = time.monotonic()
    cap = asyncio.timeout(HUNG_S)
    try:
        async with cap:
            await work
    except TimeoutError:
        if not cap.expired():       # a TimeoutError of the unit's own, not this cap
            raise
        pytest.fail(f"still waiting after {time.monotonic() - t0:.1f} s: the unit hangs on the lost connection")
    except (ConnectionLost, PoolTimeout) as e:
        return e, time.monotonic() - t0
    pytest.fail("the unit succeeded through a broken path: the fault was not injected")


@pytest.fixture(params=["server", "pooler"])
async def db(request: pytest.FixtureRequest, env: Env, toxiproxy: Toxiproxy) -> AsyncIterator[KernelDB]:
    direct = request.param == "server"
    port = toxiproxy.proxy("pg", env.cluster.port if direct else env.start_bouncer(pool_size=4))
    kdb = KernelDB(DbConfig(service="query", dsn=env.dsn("query", port), pooler="none" if direct else "pgbouncer_txn", pool_max=4))
    await kdb.start()
    try:
        # through the proxy, this test's own database on this test's own server
        assert await _select(kdb, "SELECT current_database() || ':' || current_setting('port')") == f"{env.db}:{env.cluster.port}"
        yield kdb
    finally:
        toxiproxy.reset()
        await kdb.close()


async def _recovers(db: KernelDB, toxiproxy: Toxiproxy) -> None:
    toxiproxy.reset()

    async def ok() -> bool:
        return await _select(db) == 1
    assert await until(ok, 30), "no unit succeeded within 30 s of the path coming back"


async def test_a_path_that_goes_silent_mid_unit_fails_the_unit_within_the_reply_bound(db: KernelDB, toxiproxy: Toxiproxy) -> None:
    async def unit() -> None:
        with _org():
            async with db.uow() as tx:
                assert await tx.fetchval("SELECT 1") == 1
                for stream in ("upstream", "downstream"):
                    toxiproxy.toxic("pg", "timeout", stream, timeout=0)
                await tx.fetchval("SELECT 2")
    e, took = await _fails(unit())
    print(f"silent mid-unit: {type(e).__name__} after {took:.1f}s (bound {REPLY_S:.0f}s)")
    assert isinstance(e, ConnectionLost) and REPLY_S - 1 <= took <= REPLY_S + 2
    await _recovers(db, toxiproxy)


async def test_a_unit_started_on_a_silent_path_fails_once_within_the_reply_bound(db: KernelDB, toxiproxy: Toxiproxy) -> None:
    """Through ``run``, which re-runs a safe connection loss: no reply before the first statement is not re-run (the wait may be
    the pooler's queue), so the caller waits one bound, not one per attempt."""
    for stream in ("upstream", "downstream"):
        toxiproxy.toxic("pg", "timeout", stream, timeout=0)
    ran = 0

    async def fn(tx: object) -> object:
        nonlocal ran
        ran += 1
        return await tx.fetchval("SELECT 1")  # type: ignore[attr-defined]

    async def unit() -> object:
        with _org():
            return await db.run(fn)
    e, took = await _fails(unit())
    print(f"silent at start: {type(e).__name__} after {took:.1f}s (bound {REPLY_S:.0f}s)")
    assert isinstance(e, ConnectionLost) and not e.retry_safe and ran == 0
    assert REPLY_S - 1 <= took <= REPLY_S + 2, "the unit was run again"
    await _recovers(db, toxiproxy)


async def test_a_reset_connection_fails_the_unit_at_once(db: KernelDB, toxiproxy: Toxiproxy) -> None:
    toxiproxy.toxic("pg", "reset_peer", "upstream", timeout=0)
    e, took = await _fails(_select(db))
    print(f"reset: {type(e).__name__} after {took:.1f}s")
    assert isinstance(e, ConnectionLost) and took <= FAST_S
    await _recovers(db, toxiproxy)


async def test_a_path_that_goes_down_fails_the_unit_at_once(db: KernelDB, toxiproxy: Toxiproxy) -> None:
    toxiproxy.enabled("pg", False)
    e, took = await _fails(_select(db))
    print(f"down: {type(e).__name__} after {took:.1f}s")
    assert isinstance(e, ConnectionLost) and took <= FAST_S
    await _recovers(db, toxiproxy)


async def test_a_slow_path_with_work_inside_the_statement_budget_still_succeeds(db: KernelDB, toxiproxy: Toxiproxy) -> None:
    # every round trip of the unit (begin, prepare, run, commit) counts against the server's statement budget too, so the work leaves room for them
    work_s, latency_ms = TIMEOUT_CLASSES["query"].statement_ms / 1000 - 2, 300
    for stream in ("upstream", "downstream"):
        toxiproxy.toxic("pg", "latency", stream, latency=latency_ms)
    t0 = time.monotonic()
    assert await _select(db, f"SELECT 1 FROM pg_sleep({work_s})") == 1
    took = time.monotonic() - t0
    print(f"slow: succeeded after {took:.1f}s")
    assert took >= work_s + 2 * latency_ms / 1000, "the latency toxic did not slow the unit: the fault was not injected"
