"""The boot resume claim on PostgreSQL state: the store's statements, and the fleet through outages and a slow server.

Each pod has its own claim pool (3 connections) reached through a TCP proxy of its own, so each has a pool of its own as in
production (``RuntimeDb`` shares one pool per configuration). A proxy delays every reply (a slow but healthy server) or drops every
connection and refuses new ones for a while (a failover). 0 duplicated in every leg; none unstarted but where the design fails
closed by intent. The legs marked ``resume_gate`` run on the nightly schedule and by hand (pg-runtime.yml, job resume-faults).
"""
# ruff: noqa: ANN202, C408
from __future__ import annotations

import asyncio
import logging
import os
import time
import urllib.parse
import uuid

import pytest

from app.connectors.core.sync.resume_claim import (
    OWED_ALWAYS,
    ResumeClaimStore,
    StoreUnavailable,
)
from tests.integration.coordination.resume_legs import (
    lose_redeem_replies,
    run_leg,
    wait_for_publish,
    wait_for_starts,
)
from tests.integration.pg_runtime.conftest import SERVICE, URL
from tests.support.require_service import missing

pytestmark = [pytest.mark.integration, pytest.mark.chaos, pytest.mark.timeout(3600)]
_LOG = logging.getLogger("resume_claim_it")


def _via(port: int) -> str:
    u = urllib.parse.urlsplit(URL)
    netloc = f"{u.username}:{u.password}@127.0.0.1:{port}" if u.password else f"{u.username}@127.0.0.1:{port}"
    return urllib.parse.urlunsplit((u.scheme, netloc, u.path, u.query, u.fragment))


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    if not URL:
        missing("PG_RUNTIME_TEST_URL is not set")
    monkeypatch.setenv("REDIS_MODE", "postgres")
    monkeypatch.setenv("PG_POOLER", "none")
    monkeypatch.setenv("PG_RUNTIME_SERVICE", SERVICE)
    monkeypatch.delenv("PG_LISTEN_URL", raising=False)
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "2")
    monkeypatch.setenv("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", "2")


async def _store(url: str | None = None, pool: int | None = None):
    """A store the way a pod opens it: the configuration's own pool, its own DSN (so its own pool in this process)."""
    os.environ["PG_CORE_URL"] = url or URL
    if pool is not None:
        os.environ["CONNECTOR_RESUME_PG_POOL"] = str(pool)
    try:
        store = await ResumeClaimStore.open(_LOG, None)
    finally:
        os.environ.pop("CONNECTOR_RESUME_PG_POOL", None)
    assert store is not None
    return store


def _id() -> str:
    return f"pg-{uuid.uuid4().hex[:10]}"


async def test_a_claim_is_held_for_a_peer_and_done_after_the_finish() -> None:
    a = await _store()
    cid = _id()
    first = await a.claim(cid, "tok-a", 0)
    assert first.kind == "acquired" and first.stamp > 0
    assert (await a.claim(cid, "tok-b", 0)).kind == "held"
    assert await a.finish(cid, "tok-a", started=True, stamp=first.stamp)
    assert (await a.claim(cid, "tok-b", 0)).kind == "done"
    assert (await a.claim(cid, "tok-c", OWED_ALWAYS)).kind == "acquired"
    await a.close()


async def test_one_of_two_simultaneous_claims_wins() -> None:
    a, b = await _store(), await _store(_via(await _noproxy()))
    cid = _id()
    r = await asyncio.gather(a.claim(cid, "a", 0), b.claim(cid, "b", 0))
    assert sorted(x.kind for x in r) == ["acquired", "held"]
    await a.close()
    await b.close()


async def _noproxy() -> int:
    u = urllib.parse.urlsplit(URL)
    return u.port or 5432


async def test_a_claim_asked_again_with_the_same_token_is_the_same_claim() -> None:
    a = await _store()
    cid = _id()
    one = await a.claim(cid, "t1", 0)
    two = await a.claim(cid, "t1", 0)
    assert (two.kind, two.stamp) == ("acquired", one.stamp)
    await a.close()


async def test_a_given_back_claim_leaves_no_marker_and_revokes_its_licence() -> None:
    a = await _store()
    cid = _id()
    got = await a.claim(cid, "t", 0)
    await a.finish(cid, "t", started=False, stamp=got.stamp)
    assert (await a.claim(cid, "u", 0)).kind == "acquired"
    assert await a.redeem(cid, "t") is False
    assert await a.redeem(cid, "u") is True
    assert await a.redeem(cid, "u") is True, "a redelivery of the current licence redeems again: the row's fence tells whether the first delivery began the run"
    await a.close()


async def test_a_pending_licence_lapses_and_is_adopted_and_its_old_licence_revoked() -> None:
    a = await _store()
    cid = _id()
    got = await a.claim(cid, "old", 0)
    await asyncio.sleep(2.5)
    assert (await a.claim(cid, "peer", 0)).kind == "held"
    await asyncio.sleep(2.5)
    lapsed = await a.claim(cid, "peer", 0)
    assert (lapsed.kind, lapsed.token, lapsed.stamp) == ("lapsed", "old", got.stamp)
    assert (await a.adopt(cid, "old", "new", 0))[0] == "adopted"
    assert await a.redeem(cid, "old") is False
    assert await a.redeem(cid, "new") is True
    assert (await a.adopt(cid, "old", "new", 0))[0] == "adopted", "the same adopt asked again"
    await a.close()


async def test_an_adopt_that_finds_the_old_licence_spent_confirms_instead() -> None:
    a = await _store()
    cid = _id()
    await a.claim(cid, "old", 0)
    assert await a.redeem(cid, "old") is True
    await asyncio.sleep(5.5)
    assert (await a.claim(cid, "peer", 0)).kind == "lapsed"
    assert (await a.adopt(cid, "old", "new", 0))[0] == "redeemed"
    assert await a.confirm(cid, "old") is True
    assert (await a.claim(cid, "peer", 0)).kind == "done"
    await a.close()


async def test_adopt_and_redeem_are_exclusive_under_a_race() -> None:
    a = await _store()
    cids = [_id() for _ in range(30)]
    for cid in cids:
        await a.claim(cid, "old", 0)
    await asyncio.sleep(5.5)
    results = await asyncio.gather(*[asyncio.gather(a.adopt(cid, "old", "new", 0), a.redeem(cid, "old")) for cid in cids])
    for (kind, _stamp), redeemed in results:
        assert (kind == "adopted") != redeemed, (kind, redeemed)
    await a.close()


async def test_the_clock_is_the_stores_not_the_pods(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncpg

    conn = await asyncpg.connect(os.environ.get("PG_ADMIN_URL") or URL)
    try:
        store_ms = int(await conn.fetchval("SELECT (extract(epoch FROM clock_timestamp()) * 1000)::bigint"))
    finally:
        await conn.close()
    a = await _store()
    import app.connectors.core.sync.resume_claim as rc

    # this process's boot: the store's time less the process's age (the consumers and the drain run before the store opens)
    age_ms = (time.monotonic() - rc._p().started) * 1000
    assert abs(a.boot_ms - (store_ms - age_ms)) < 3000

    real = time.time
    monkeypatch.setattr(rc.time, "time", lambda: real() + 120)  # inside the supported envelope: no skew alarm is logged
    got = await a.claim(_id(), "t", 0)
    assert abs(got.stamp - store_ms) < 4000, "the stamp is the database's time, whatever the pod's clock says"
    await a.close()


async def test_a_database_that_cannot_be_reached_is_unavailable_not_absent() -> None:
    os.environ["PG_CORE_URL"] = _via(1)
    with pytest.raises(StoreUnavailable):
        await ResumeClaimStore.open(_LOG, None)


# --- the fleet ---------------------------------------------------------------------------------------------------------------


def _fleet(pool: int | None = None):
    u = urllib.parse.urlsplit(URL)

    async def make(i: int, port: int):
        return await _store(_via(port), pool)

    return dict(upstream=(u.hostname, u.port), make_store=make)


def _ids(n: int) -> list[str]:
    return [f"pgf-{uuid.uuid4().hex[:8]}" for _ in range(n)]


def _assert_once(world, ids, *, unstarted_ok: bool = False) -> None:
    r = world.report()
    print(f"LEG connectors={len(ids)} dup={r['dup']} unstarted={r['unstarted']} dropped_licences={r['dropped_licences']} unchecked={world.unchecked_licences}")
    assert r["dup"] == 0, f"{r['dup']} of {len(ids)} connectors started twice: {r}"
    if not unstarted_ok:
        assert r["unstarted"] == 0, f"{r['unstarted']} connectors left unstarted: {r}"


async def test_two_pods_booting_together_start_each_connector_once() -> None:
    ids = _ids(60)
    world = await run_leg(ids, **_fleet(), limit=90, flagged={*ids[:15]}, queued={*ids[:5]})
    _assert_once(world, ids)


@pytest.mark.parametrize(
    "outage",
    [10, 30, pytest.param(45, marks=pytest.mark.resume_gate), pytest.param(60, marks=pytest.mark.resume_gate), pytest.param(120, marks=pytest.mark.resume_gate)],
)
async def test_an_outage_mid_resume_duplicates_nothing(monkeypatch: pytest.MonkeyPatch, outage: int) -> None:
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "20")
    monkeypatch.setenv("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", "10")
    ids = _ids(120)

    async def fault(world, proxies) -> None:
        await wait_for_starts(world, 30)
        for p in proxies:
            p.failover(outage)
        await asyncio.sleep(outage)

    world = await run_leg(ids, **_fleet(), fault=fault, limit=outage + 300, delay=0.02)
    _assert_once(world, ids)


@pytest.mark.resume_gate
async def test_two_outages_in_a_row_duplicate_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "20")
    monkeypatch.setenv("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", "10")
    ids = _ids(120)

    async def fault(world, proxies) -> None:
        await wait_for_starts(world, 30)
        for gap, down in ((0, 30), (12, 30)):
            await asyncio.sleep(gap)
            for p in proxies:
                p.failover(down)
            await asyncio.sleep(down)

    world = await run_leg(ids, **_fleet(), fault=fault, limit=500, delay=0.02)
    _assert_once(world, ids)


async def test_every_session_of_the_login_terminated_mid_boot_duplicates_nothing() -> None:
    import asyncpg

    ids = _ids(80)

    async def fault(world, proxies) -> None:
        await wait_for_starts(world, 20)
        conn = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        try:
            await conn.fetch(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1 AND pid <> pg_backend_pid()",
                urllib.parse.urlsplit(URL).username,
            )
        finally:
            await conn.close()

    world = await run_leg(ids, **_fleet(), fault=fault, limit=120, delay=0.02)
    _assert_once(world, ids)


@pytest.mark.parametrize(
    ("delay", "pool"),
    [
        (0.2, 1), (0.2, 2), (0.2, 4), (0.2, None),
        (0.5, 4), (0.5, None),
        pytest.param(0.5, 1, marks=pytest.mark.resume_gate), pytest.param(0.5, 2, marks=pytest.mark.resume_gate),
        pytest.param(0.8, 1, marks=pytest.mark.resume_gate), pytest.param(0.8, 2, marks=pytest.mark.resume_gate),
        pytest.param(0.8, 4, marks=pytest.mark.resume_gate), pytest.param(0.8, None, marks=pytest.mark.resume_gate),
        pytest.param(1.0, 1, marks=pytest.mark.resume_gate), pytest.param(1.0, 2, marks=pytest.mark.resume_gate),
        pytest.param(1.0, 4, marks=pytest.mark.resume_gate), pytest.param(1.0, None, marks=pytest.mark.resume_gate),
    ],
)
async def test_a_slow_but_healthy_server_duplicates_nothing_and_leaves_nothing_unstarted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, delay: float, pool: int | None
) -> None:
    """40 connectors per pod on a server that is late with every reply, claim pool of 1, 2, 4 or the default (3). The claim
    store's own pool is the lane limit: a slow reply is never read as a dead server, and the production lease (120 s) is kept by
    the batched renew. At pool 3 and above 0.5 s per reply is inside the supported envelope; below it, the connectors are served
    late, never twice."""
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "120")
    monkeypatch.setenv("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", "120")
    ids = _ids(40)
    world = await run_leg(ids, **_fleet(pool), limit=3400 if delay >= 0.5 else 400, delay=delay)
    _assert_once(world, ids)
    if pool is None or pool >= 3:  # inside the supported envelope a slow reply is never counted as a failure; below it a call may run out its time
        assert not [r for r in caplog.records if "store call" in r.getMessage() and "failed" in r.getMessage()], "a slow reply counted as a failure"


async def test_a_peer_holding_the_connectors_lock_is_contention_not_a_failing_store(caplog: pytest.LogCaptureFixture) -> None:
    """A session outside the pods holds the advisory lock of 8 connectors for 8 s: their claims wait (lock timeout 2 s), are asked
    again and start once the lock is free. It is no store error."""
    import asyncpg

    ids = _ids(40)

    async def fault(world, proxies) -> None:
        conn = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        try:
            async with conn.transaction():
                for cid in ids[:8]:
                    await conn.fetchval("SELECT pg_advisory_xact_lock(hashtextextended($1::text, 0))", f"resume2:{cid}")
                await asyncio.sleep(8)
        finally:
            await conn.close()

    world = await run_leg(ids, **_fleet(), fault=fault, limit=120)
    _assert_once(world, ids)
    assert not [r for r in caplog.records if "store call" in r.getMessage() and "failed" in r.getMessage()]


async def test_a_redeem_whose_reply_is_lost_does_not_lose_the_start() -> None:
    ids = _ids(40)
    fleet = _fleet()
    fleet["make_store"] = lose_redeem_replies(fleet["make_store"], 8)
    world = await run_leg(ids, **fleet, limit=120)
    _assert_once(world, ids)


async def test_an_event_redelivered_after_a_completed_start_is_dropped_by_the_row() -> None:
    ids = _ids(40)
    world = await run_leg(ids, **_fleet(), limit=120, redeliver_after=2.0)
    _assert_once(world, ids)
    assert world.fenced > 0, "no redelivery reached the fence"


async def test_a_zombie_consumer_and_its_successor_start_the_connector_once() -> None:
    ids = _ids(40)
    world = await run_leg(ids, **_fleet(), limit=120, redeliver_after=1.0, consumer_init=6.0)
    _assert_once(world, ids)
    assert world.fenced > 0


@pytest.mark.resume_gate
async def test_a_zombie_consumer_slower_than_any_grace_and_its_successor_start_the_connector_once() -> None:
    """The first consumer redeems and then spends 130 s before its first status write (more than the 120 s a time-based rule would
    allow); the event goes to a second consumer at once. The row's compare-and-set, not a clock, lets exactly one of them start."""
    ids = _ids(20)
    world = await run_leg(ids, **_fleet(), limit=300, redeliver_after=1.0, consumer_init=130.0)
    _assert_once(world, ids)
    assert world.fenced > 0


async def test_a_shutdown_between_the_publish_and_the_finish_does_not_start_the_connector_again(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pod 0 publishes, its consumer redeems and spends 12 s in the connector's init before the first status write, and the pod is
    stopped while its finishes are still in flight (every reply is 0.2 s late): the licence is written as started, never given
    back, so the peer's waiter finds the marker and does not start the connector a second time."""
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "8")
    monkeypatch.setenv("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", "4")
    ids = _ids(30)

    async def fault(world, proxies) -> None:
        await wait_for_publish(world)
        await world.shutdown(0)

    world = await run_leg(ids, **_fleet(), fault=fault, limit=120, delay=0.2, consumer_init=12.0, run_seconds=0.5)
    _assert_once(world, ids)


@pytest.mark.parametrize(("delay", "trials"), [(0.0, 400), (0.05, 150)])
async def test_a_redeem_in_flight_is_never_given_back_unstarted(delay: float, trials: int) -> None:
    """A redeem that has deleted the licence row but not yet committed, and the finish that gives the licence back unstarted, race on
    two connections of their own: the finish must wait for the redeem and write the marker (the redeemed event starts the connector).
    A finish that only reads the spent row misses the redeem under read committed and frees the connector for a peer's second start."""
    import random

    from tests.support.resume_proxy import DelayProxy

    u = urllib.parse.urlsplit(URL)
    async with DelayProxy(u.hostname, u.port, delay=delay) as pa, DelayProxy(u.hostname, u.port, delay=delay) as pb:
        a, b = await _store(_via(pa)), await _store(_via(pb))
        try:
            violations, redeemed = [], 0
            for i in range(trials):
                cid, tok = _id(), f"t-{i}"
                assert (await a.claim(cid, tok, 1)).kind == "acquired"
                gap = random.uniform(0, 4 * max(delay, 0.01))

                async def fin(cid=cid, tok=tok, gap=gap):
                    await asyncio.sleep(gap)
                    return await a.finish(cid, tok, started=False, stamp=0)

                ok, _ = await asyncio.gather(b.redeem(cid, tok), fin())
                redeemed += bool(ok)
                if ok and (await a.claim(cid, f"peer-{i}", 1)).kind == "acquired":
                    violations.append((cid, gap))
        finally:
            await a.close()
            await b.close()
    assert redeemed, "no redeem won: the race was not exercised"
    assert not violations, f"{len(violations)} of {trials} redeemed licences were given back unstarted and a peer acquired the connector"
