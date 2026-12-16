"""The boot resume claim on PostgreSQL state when the server fails or is slow: one start per connector, whatever the outage.

Pods boot through ``resume_sync_services`` unmodified, each with its own claim store, its own connection pool (each reaches
the server through a TCP proxy of its own, so each has a configuration of its own: ``RuntimeDb`` shares one pool per
configuration and event loop) and its own pool lanes. A proxy delays every reply (a slow but healthy server), or drops every
connection and refuses new ones for a while (a failover). ``pg_terminate_backend`` kills every session of the login mid-boot.

Same bar as the Redis legs (tests/integration/coordination/test_resume_claim_redis.py): at most 2 of the connectors start
twice for any outage length and for repeated outages, none is left unstarted, and a slow server never reads as a dead one.
The legs marked ``resume_gate`` run on the nightly schedule and by hand, the others on a pull request: both in the pg-runtime
workflow's resume-faults job (``-m chaos``).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
import urllib.parse
import uuid

import pytest

from app.connectors.core.sync.resume_claim import PgResumeClaimStore
from app.services.pg_runtime import RuntimeDb
from app.services.pg_state import PgState
from tests.integration.coordination.resume_harness import DelayProxy, Pods
from tests.integration.pg_runtime.conftest import URL
from tests.support.require_service import missing

pytestmark = [pytest.mark.integration, pytest.mark.chaos, pytest.mark.timeout(1500)]

LEASE = 20
_LOG = logging.getLogger("resume_claim_it")


def _via(port: int) -> str:
    u = urllib.parse.urlsplit(URL)
    netloc = f"{u.username}:{u.password}@127.0.0.1:{port}" if u.password else f"{u.username}@127.0.0.1:{port}"
    return urllib.parse.urlunsplit((u.scheme, netloc, u.path, u.query, u.fragment))


def _stores(monkeypatch: pytest.MonkeyPatch, urls: list[str], pool: int | None, lease: int = LEASE) -> list[PgResumeClaimStore]:
    """One store per pod, each on a ``RuntimeDb`` of its own configuration (its own URL): its own pool, as in production."""
    monkeypatch.setenv("PG_POOLER", "none")
    monkeypatch.delenv("PG_LISTEN_URL", raising=False)
    if pool:
        monkeypatch.setenv("PG_POOL_MAX", str(pool))
    else:
        monkeypatch.delenv("PG_POOL_MAX", raising=False)
    stores = []
    for url in urls:
        monkeypatch.setenv("PG_CORE_URL", url)
        runtime = RuntimeDb()
        assert runtime.cfg.dsn == url  # read now: the configuration is fixed at first use
        store = PgResumeClaimStore(_LOG, PgState(runtime))
        store.lease_seconds = lease
        store.window_seconds = 600
        stores.append(store)
    return stores


async def _close_pools(stores: list[PgResumeClaimStore]) -> None:
    """The pools of these stores end with the test: left open, a pool keeps retrying a proxy that is gone."""
    for store in stores:
        db = await store._state.rt.db()
        await db.close()


LAPSE_LINES = ("taken over by another process", "no longer held when it finished", "was lost")


async def _run(
    monkeypatch: pytest.MonkeyPatch,
    *,
    orgs: int = 4,
    connectors_each: int = 40,
    delay: float = 0.05,
    pool: int | None = None,
    outages: list[tuple[float, float]] | None = None,
    after_starts: int | None = 40,
    pods_n: int = 2,
    kill_sessions: bool = False,
    hold_locks: float = 0.0,
    drain: float = 60.0,
    lease: int = LEASE,
    caplog: pytest.LogCaptureFixture | None = None,
) -> tuple[Pods, list[str], list[float]]:
    """Boot the pods; returns them, the connector ids and the seconds from the first outage's start to each trip of the
    breaker (an empty list: no trip)."""
    if not URL:
        missing("PG_RUNTIME_TEST_URL is not set")
    ids = [f"pgf-{uuid.uuid4().hex[:8]}" for _ in range(orgs * connectors_each)]
    pods = Pods()
    u = urllib.parse.urlsplit(URL)
    first_outage_at: list[float] = []
    proxies = [DelayProxy(u.hostname, u.port, delay=delay) for _ in range(pods_n)]
    async with contextlib.AsyncExitStack() as stack:
        ports = [await stack.enter_async_context(px) for px in proxies]
        stores = _stores(monkeypatch, [_via(port) for port in ports], pool, lease)
        stack.push_async_callback(_close_pools, stores)

        async def faults() -> None:
            first = True
            for before, down in outages or []:
                if first and after_starts is not None:
                    await pods.wait_for_starts(after_starts)
                else:
                    await asyncio.sleep(before)
                if first:
                    first_outage_at.append(time.time())
                first = False
                for px in proxies:
                    px.failover(down)
                await asyncio.sleep(down)

        async def terminate() -> None:
            import asyncpg

            await pods.wait_for_starts(60)
            conn = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
            try:
                await conn.fetch(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1 AND pid <> pg_backend_pid()",
                    urllib.parse.urlsplit(URL).username,
                )
            finally:
                await conn.close()

        async def hold() -> None:
            """A session outside the pods holds the advisory lock of 8 connectors: their claims wait for it (lock timeout 2 s)."""
            import asyncpg

            conn = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
            try:
                async with conn.transaction():
                    for cid in ids[:8]:
                        await conn.fetchval("SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", f"resume:{cid}")
                    await asyncio.sleep(hold_locks)
            finally:
                await conn.close()

        fault = asyncio.create_task(terminate() if kill_sessions else hold() if hold_locks else faults())
        await asyncio.wait_for(pods.boot_stores(stores, ids, orgs=orgs, drain_seconds=drain), 1000)
        await fault
    trips = [
        r.created - (first_outage_at[0] if first_outage_at else 0.0)
        for r in (caplog.records if caplog else [])
        if "are parked for up to" in r.getMessage()
    ]
    return pods, ids, trips


def _assert_once(pods: Pods, ids: list[str], allowed: int = 0) -> None:
    assert set(pods.runs) == set(ids), f"{len(set(ids) - set(pods.runs))} connectors left unstarted"
    assert pods.duplicated <= allowed, f"{pods.duplicated} of {len(ids)} connectors started twice"


def _lapses(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Lines saying a lease lapsed behind its holder and a peer took it over (or the holder found it gone)."""
    return [r.getMessage() for r in caplog.records if any(m in r.getMessage() for m in LAPSE_LINES)]


async def test_a_healthy_server_resumes_each_connector_once(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    pods, ids, trips = await _run(monkeypatch, outages=None, caplog=caplog)
    _assert_once(pods, ids)
    assert not trips


@pytest.mark.parametrize("outage", [5.0, 10.0])
async def test_a_short_failover_is_ridden_out_and_resumes_nothing_twice(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, outage: float
) -> None:
    pods, ids, trips = await _run(monkeypatch, outages=[(0.0, outage)], caplog=caplog)
    _assert_once(pods, ids)
    assert not trips, "shorter than the ride-out: the breaker stays shut"


@pytest.mark.parametrize(
    ("leg", "outages"),
    [
        # (seconds before, seconds down): the first from the 40th start, the next from the end of the one before
        ("30s", [(0.0, 30.0)]),
        ("45s", [(0.0, 45.0)]),
        pytest.param("60s", [(0.0, 60.0)], marks=pytest.mark.resume_gate),
        pytest.param("120s", [(0.0, 120.0)], marks=pytest.mark.resume_gate),
        ("30s+5s+30s", [(0.0, 30.0), (5.0, 30.0)]),
        # a gap the probe (every 5 s) sees: the second outage is parked as a new one, not given up on
        pytest.param("30s+12s+30s", [(0.0, 30.0), (12.0, 30.0)], marks=pytest.mark.resume_gate),
        pytest.param("10s+0.5s+10s", [(0.0, 10.0), (0.5, 10.0)], marks=pytest.mark.resume_gate),
    ],
)
async def test_an_outage_of_any_length_or_two_in_a_row_is_waited_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, leg: str, outages: list[tuple[float, float]]
) -> None:
    """Every connection dropped and new ones refused mid-boot. Past the ride-out the store is shut and the connectors that
    wait are parked until it answers: before, the claim calls on PostgreSQL had no ride-out at all (three errors tripped
    the store within 2-3 s) and the wait ended 30 s after the trip, so a 30 s outage resumed every connector twice.

    The first trip comes only after the ride-out (the 20 s lease): a store given up on at the first three errors, as before,
    trips within a few seconds of the outage and is caught here even when the park alone would absorb the outage."""
    pods, ids, trips = await _run(monkeypatch, outages=outages, caplog=caplog)
    print(f"PG-OUTAGE-LEG {leg} duplicated={pods.duplicated} of {len(ids)}")
    _assert_once(pods, ids, allowed=2)
    assert trips and min(trips) >= 15.0, f"the breaker shut {min(trips, default=0):.1f} s into the outage: no ride-out"


async def test_every_session_of_the_login_terminated_mid_boot_resumes_nothing_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    pods, ids, _ = await _run(monkeypatch, kill_sessions=True)
    _assert_once(pods, ids)


async def test_a_peer_holding_the_connectors_lock_is_contention_not_a_failing_store(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A session outside the pods holds the advisory lock of 8 connectors for 8 s: their claims wait for it (lock timeout 2 s),
    are asked again, and start once the lock is free. It is no store error (the breaker stays shut, no call counted) and it
    is not logged as a failure: a wait for the lock that ran out is the runtime's ``LockTimeout``, logged at DEBUG here."""
    with caplog.at_level(logging.DEBUG, logger="app.core.db.uow"):
        pods, ids, trips = await _run(monkeypatch, connectors_each=40, hold_locks=8.0, drain=120.0, caplog=caplog)
    _assert_once(pods, ids)
    assert not trips
    assert not [r for r in caplog.records if "store call" in r.getMessage()], "a lock wait counted as a store error"
    loud = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "LockTimeout" in str(r.__dict__)]
    assert not loud, loud[:2]


@pytest.mark.parametrize(
    ("delay", "pool"),
    [
        (0.2, 4),
        (0.5, 4),
        (0.2, None),
        pytest.param(0.5, None, marks=pytest.mark.resume_gate),
    ],
    ids=["0.2s-pool4", "0.5s-pool4", "0.2s-default-pool", "0.5s-default-pool"],
)
async def test_a_slow_but_healthy_server_is_not_read_as_a_dead_one(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, delay: float, pool: int | None
) -> None:
    """40 connectors in one org per pod (32 admissions at once) on a server that is late with every reply. The calls wait
    for a lane sized to the pool, not for a pooled connection inside their own time budget: no call times out, the breaker
    stays shut, no lease lapses behind its holder (no peer takes one over) and nothing is started twice. The lease is the
    production 120 s: with a 20 s one 40 heartbeats every 5 s pass through one renew lane, a load no deployment has."""
    pods, ids, trips = await _run(monkeypatch, orgs=1, connectors_each=40, delay=delay, pool=pool, outages=None, caplog=caplog, drain=400.0, lease=120)
    _assert_once(pods, ids)
    assert not trips, "the store was shut: a slow reply counted as a failure"
    assert not [r for r in caplog.records if "renew failed" in r.getMessage() or "store call" in r.getMessage()]
    assert not _lapses(caplog), f"{len(_lapses(caplog))} leases lapsed behind their holders: {_lapses(caplog)[:2]}"
