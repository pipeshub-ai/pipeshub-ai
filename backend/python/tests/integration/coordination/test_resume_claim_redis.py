"""The boot resume claim on a real Redis (7.2 and the 6.2 floor): the store's scripts, and the fleet through outages.

The first half drives ``RedisResumeClaimStore`` itself (claim, held, lapsed, adopt, confirm, finish, redeem: every script and its
clock). The second half boots simulated pods with the real phase functions over a proxy that delays or drops the connection
(``tests/support/resume_world.py``). Both read the server given by ``REDIS_RUNTIME_TEST_URL`` and ``REDIS_FLOOR_TEST_URL``.
"""
# ruff: noqa: ANN201, ANN202, C408
from __future__ import annotations

import asyncio
import os
import time
import uuid

import pytest

from app.connectors.core.sync.resume_claim import (
    OWED_ALWAYS,
    ResumeClaimStore,
    StoreUnavailable,
)
from app.services.messaging.config import RedisConfig
from tests.integration.coordination.resume_legs import (
    LOG,
    lose_redeem_replies,
    run_leg,
    wait_for_publish,
    wait_for_starts,
)
from tests.support.require_service import missing

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(params=["REDIS_RUNTIME_TEST_URL", "REDIS_FLOOR_TEST_URL"], ids=["current", "floor-6.2"])
async def redis_server(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    url = os.environ.get(request.param, "")
    if not url:
        missing(f"{request.param} is not set")
    host, _, port = url.rpartition(":")
    import redis.asyncio as aioredis

    client = aioredis.Redis(host=host, port=int(port), decode_responses=True)
    try:
        await asyncio.wait_for(client.ping(), timeout=10)
    except Exception as exc:
        await client.aclose()
        missing(f"Redis at {url} does not answer: {exc}")
    monkeypatch.delenv("REDIS_MODE", raising=False)
    monkeypatch.setenv("MESSAGE_BROKER", "redis")
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "2")
    monkeypatch.setenv("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", "2")
    yield host, int(port), client
    await client.aclose()


async def _open(host: str, port: int):
    store = await ResumeClaimStore.open(LOG, RedisConfig(host=host, port=port))
    assert store is not None
    return store


def _id() -> str:
    return f"it-{uuid.uuid4().hex[:10]}"


async def test_a_claim_is_held_for_a_peer_and_done_after_the_finish(redis_server) -> None:
    host, port, _ = redis_server
    a, b = await _open(host, port), await _open(host, port)
    cid = _id()
    first = await a.claim(cid, "tok-a", 0)
    assert first.kind == "acquired" and first.stamp > 0
    assert (await b.claim(cid, "tok-b", 0)).kind == "held"
    assert await a.finish(cid, "tok-a", started=True, stamp=first.stamp)
    assert (await b.claim(cid, "tok-b", 0)).kind == "done"
    assert (await b.claim(cid, "tok-b", OWED_ALWAYS)).kind == "acquired", "an always-owed connector is never skipped by a marker"
    await a.close()
    await b.close()


async def test_a_claim_asked_again_with_the_same_token_is_the_same_claim(redis_server) -> None:
    host, port, _ = redis_server
    a = await _open(host, port)
    cid = _id()
    one = await a.claim(cid, "t1", 0)
    two = await a.claim(cid, "t1", 0)
    assert (two.kind, two.stamp) == ("acquired", one.stamp)
    await a.close()


async def test_a_marker_covers_only_the_interruptions_before_it(redis_server) -> None:
    host, port, _ = redis_server
    a = await _open(host, port)
    cid = _id()
    stamp = int(time.time() * 1000) - 10_000
    got = await a.claim(cid, "t", stamp)
    assert got.stamp == stamp, "an owed claim is stamped with the interruption it covers"
    await a.finish(cid, "t", started=True, stamp=got.stamp)
    assert (await a.claim(cid, "u", stamp)).kind == "done"
    assert (await a.claim(cid, "v", stamp + 1)).kind == "acquired"
    await a.close()


async def test_a_given_back_claim_leaves_no_marker_and_revokes_its_licence(redis_server) -> None:
    host, port, _ = redis_server
    a = await _open(host, port)
    cid = _id()
    got = await a.claim(cid, "t", 0)
    await a.finish(cid, "t", started=False, stamp=got.stamp)
    assert (await a.claim(cid, "u", 0)).kind == "acquired"
    assert await a.redeem(cid, "t") is False
    assert await a.redeem(cid, "u") is True
    assert await a.redeem(cid, "u") is True, "a redelivery of the current licence redeems again: the row's fence tells whether the first delivery began the run"
    await a.close()


async def test_a_pending_licence_lapses_and_is_adopted_or_confirmed(redis_server) -> None:
    host, port, _ = redis_server
    a = await _open(host, port)
    cid = _id()
    got = await a.claim(cid, "old", 0)
    assert (await a.claim(cid, "peer", 0)).kind == "held"
    await asyncio.sleep(2.2)  # the lease lapses; the takeover grace has not
    assert (await a.claim(cid, "peer", 0)).kind == "held"
    await asyncio.sleep(2.2)
    lapsed = await a.claim(cid, "peer", 0)
    assert (lapsed.kind, lapsed.token, lapsed.stamp) == ("lapsed", "old", got.stamp)
    kind, stamp = await a.adopt(cid, "old", "new", 0)
    assert kind == "adopted" and stamp > 0
    assert await a.redeem(cid, "old") is False, "a takeover revokes the licence it takes over"
    assert await a.redeem(cid, "new") is True
    # the same adopt asked again (its reply was lost) is the same adopt
    assert (await a.adopt(cid, "old", "new", 0))[0] == "adopted"
    await a.close()


async def test_an_adopt_that_finds_the_old_licence_spent_confirms_instead(redis_server) -> None:
    host, port, _ = redis_server
    a = await _open(host, port)
    cid = _id()
    await a.claim(cid, "old", 0)
    assert await a.redeem(cid, "old") is True  # the consumer started the run
    await asyncio.sleep(4.5)
    assert (await a.claim(cid, "peer", 0)).kind == "lapsed"
    assert (await a.adopt(cid, "old", "new", 0))[0] == "redeemed"
    assert await a.confirm(cid, "old") is True
    assert (await a.claim(cid, "peer", 0)).kind == "done"
    await a.close()


async def test_an_always_owed_adopt_goes_ahead_over_a_spent_licence(redis_server) -> None:
    host, port, _ = redis_server
    a = await _open(host, port)
    cid = _id()
    await a.claim(cid, "old", OWED_ALWAYS)
    assert await a.redeem(cid, "old") is True
    await asyncio.sleep(4.5)
    assert (await a.claim(cid, "peer", OWED_ALWAYS)).kind == "lapsed"
    assert (await a.adopt(cid, "old", "new", OWED_ALWAYS))[0] == "adopted"
    await a.close()


async def test_adopt_and_redeem_are_exclusive_under_a_race(redis_server) -> None:
    """Whatever the interleaving, the old licence is spent by exactly one of the consumer's redeem and the adopt."""
    host, port, _ = redis_server
    a = await _open(host, port)
    cids = [_id() for _ in range(40)]
    for cid in cids:
        await a.claim(cid, "old", 0)
    await asyncio.sleep(4.5)  # every lease lapsed and every pending is past the grace
    results = await asyncio.gather(*[asyncio.gather(a.adopt(cid, "old", "new", 0), a.redeem(cid, "old")) for cid in cids])
    for (kind, _stamp), redeemed in results:
        assert (kind == "adopted") != redeemed, (kind, redeemed)
    await a.close()


async def test_the_clock_is_the_stores_not_the_pods(redis_server, monkeypatch: pytest.MonkeyPatch) -> None:
    host, port, client = redis_server
    a = await _open(host, port)
    sec, usec = await client.time()
    store_ms = int(sec) * 1000 + int(usec) // 1000
    import app.connectors.core.sync.resume_claim as rc

    # this process's boot: the store's time less the process's age (the consumers and the drain run before the store opens)
    age_ms = (time.monotonic() - rc._p().started) * 1000
    assert abs(a.boot_ms - (store_ms - age_ms)) < 2000

    real = time.time
    monkeypatch.setattr(rc.time, "time", lambda: real() + 120)  # this pod's clock is 2 minutes fast: inside the supported envelope, so no skew alarm is logged
    cid = _id()
    got = await a.claim(cid, "t", 0)
    assert abs(got.stamp - store_ms) < 3000, "the stamp is the store's time, whatever the pod's clock says"
    await a.close()


async def test_a_store_that_cannot_be_reached_is_unavailable_not_absent() -> None:
    with pytest.raises(StoreUnavailable):
        await ResumeClaimStore.open(LOG, RedisConfig(host="127.0.0.1", port=1))


# --- the fleet ---------------------------------------------------------------------------------------------------------------


def _fleet(host: str, port: int):
    async def make(i: int, proxy_port: int):
        return await _open("127.0.0.1", proxy_port)

    return dict(upstream=(host, port), make_store=make)


def _ids(n: int) -> list[str]:
    return [f"f-{uuid.uuid4().hex[:8]}" for _ in range(n)]


def _assert_once(world, ids, *, unstarted_ok: bool = False) -> None:
    r = world.report()
    print(f"LEG connectors={len(ids)} dup={r['dup']} unstarted={r['unstarted']} dropped_licences={r['dropped_licences']} unchecked={world.unchecked_licences}")
    assert r["dup"] == 0, f"{r['dup']} of {len(ids)} connectors started twice: {r}"
    if not unstarted_ok:
        assert r["unstarted"] == 0, f"{r['unstarted']} connectors left unstarted: {r}"


async def test_two_pods_booting_together_start_each_connector_once(redis_server) -> None:
    host, port, _ = redis_server
    ids = _ids(60)
    world = await run_leg(ids, **_fleet(host, port), limit=60, flagged={*ids[:15]}, queued={*ids[:5]})
    _assert_once(world, ids)
    assert world.report()["dup_queued"] == 0


@pytest.mark.parametrize(
    "outage", [10, 30, *(pytest.param(n, marks=pytest.mark.resume_gate) for n in (45, 60, 120))]
)
async def test_an_outage_at_the_start_of_the_resume_duplicates_nothing(redis_server, monkeypatch: pytest.MonkeyPatch, outage: int) -> None:
    host, port, _ = redis_server
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "20")
    monkeypatch.setenv("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", "10")
    ids = _ids(160)

    async def fault(world, proxies) -> None:
        await wait_for_starts(world, 40)
        for p in proxies:
            p.failover(outage)
        await asyncio.sleep(outage)

    world = await run_leg(ids, **_fleet(host, port), fault=fault, limit=outage + 240, delay=0.05)
    _assert_once(world, ids)


@pytest.mark.resume_gate
async def test_two_outages_in_a_row_duplicate_nothing(redis_server, monkeypatch: pytest.MonkeyPatch) -> None:
    host, port, _ = redis_server
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "20")
    monkeypatch.setenv("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", "10")
    ids = _ids(160)

    async def fault(world, proxies) -> None:
        await wait_for_starts(world, 40)
        for gap, down in ((0, 30), (12, 30)):
            await asyncio.sleep(gap)
            for p in proxies:
                p.failover(down)
            await asyncio.sleep(down)

    world = await run_leg(ids, **_fleet(host, port), fault=fault, limit=420, delay=0.05)
    _assert_once(world, ids)


async def test_a_read_only_primary_duplicates_nothing(redis_server, monkeypatch: pytest.MonkeyPatch) -> None:
    """REPLICAOF on the real server: reads answer, every write fails with READONLY, as a primary does while it is demoted."""
    host, port, client = redis_server
    if os.environ.get("COORDINATION_REDIS_DISPOSABLE") != "1":
        missing("COORDINATION_REDIS_DISPOSABLE=1 is not set: this case changes the server's role")
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "20")
    monkeypatch.setenv("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", "10")
    ids = _ids(100)

    async def fault(world, proxies) -> None:
        await wait_for_starts(world, 20)
        await client.execute_command("REPLICAOF", "127.0.0.1", 1)
        await asyncio.sleep(12)
        await client.execute_command("REPLICAOF", "NO", "ONE")

    try:
        world = await run_leg(ids, **_fleet(host, port), fault=fault, limit=200, delay=0.05)
    finally:
        await client.execute_command("REPLICAOF", "NO", "ONE")
    _assert_once(world, ids)


async def test_a_paused_server_duplicates_nothing(redis_server, monkeypatch: pytest.MonkeyPatch) -> None:
    """CLIENT PAUSE ... ALL: connections stay up and every command waits."""
    host, port, client = redis_server
    if os.environ.get("COORDINATION_REDIS_DISPOSABLE") != "1":
        missing("COORDINATION_REDIS_DISPOSABLE=1 is not set: this case pauses every client of the server")
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "20")
    monkeypatch.setenv("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", "10")
    ids = _ids(100)

    async def fault(world, proxies) -> None:
        await wait_for_starts(world, 20)
        await client.execute_command("CLIENT", "PAUSE", 8000, "ALL")
        await asyncio.sleep(8)

    world = await run_leg(ids, **_fleet(host, port), fault=fault, limit=200, delay=0.05)
    _assert_once(world, ids)


@pytest.mark.resume_gate
async def test_a_store_that_dies_mid_boot_with_production_defaults_does_not_hold_the_consumers(redis_server, monkeypatch: pytest.MonkeyPatch) -> None:
    """The shape of the 30 minute stall: production lease and wait, the store dies during the resume and stays dead for a
    while. The consumers are up in init time (they never wait for the store), the connectors wait parked, and once the store
    is back each one starts once."""
    host, port, _ = redis_server
    for var in ("CONNECTOR_RESUME_LEASE_SECONDS", "CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS"):
        monkeypatch.delenv(var, raising=False)
    ids = _ids(120)
    seen: dict[str, float] = {}

    async def fault(world, proxies) -> None:
        await wait_for_starts(world, 5)
        for p in proxies:
            p.kill()
        t0 = time.monotonic()
        await asyncio.gather(*(p.up.wait() for p in world.pods))
        seen["consumers"] = time.monotonic() - t0
        await asyncio.sleep(20)
        for p in proxies:
            p.failover(0)  # back

    world = await run_leg(ids, **_fleet(host, port), fault=fault, limit=300, delay=0.1)
    assert seen["consumers"] < 5, "the consumers waited for the store"
    _assert_once(world, ids)


async def test_a_redeem_whose_reply_is_lost_does_not_lose_the_start(redis_server) -> None:
    host, port, _ = redis_server
    ids = _ids(40)
    fleet = _fleet(host, port)
    fleet["make_store"] = lose_redeem_replies(fleet["make_store"], 8)
    world = await run_leg(ids, **fleet, limit=120)
    _assert_once(world, ids)


async def test_an_event_redelivered_after_a_completed_start_is_dropped_by_the_row(redis_server) -> None:
    host, port, _ = redis_server
    ids = _ids(40)
    world = await run_leg(ids, **_fleet(host, port), limit=120, redeliver_after=2.0)
    _assert_once(world, ids)
    assert world.fenced > 0, "no redelivery reached the fence"


async def test_a_zombie_consumer_and_its_successor_start_the_connector_once(redis_server) -> None:
    host, port, _ = redis_server
    ids = _ids(40)
    world = await run_leg(ids, **_fleet(host, port), limit=120, redeliver_after=1.0, consumer_init=6.0)
    _assert_once(world, ids)
    assert world.fenced > 0


@pytest.mark.resume_gate
async def test_a_zombie_consumer_slower_than_any_grace_and_its_successor_start_the_connector_once(redis_server) -> None:
    """The first consumer redeems and then spends 130 s before its first status write (more than the 120 s a time-based rule would
    allow); the event goes to a second consumer at once. The row's compare-and-set, not a clock, lets exactly one of them start."""
    host, port, _ = redis_server
    ids = _ids(20)
    world = await run_leg(ids, **_fleet(host, port), limit=300, redeliver_after=1.0, consumer_init=130.0)
    _assert_once(world, ids)
    assert world.fenced > 0


async def test_a_shutdown_between_the_publish_and_the_finish_does_not_start_the_connector_again(redis_server, monkeypatch: pytest.MonkeyPatch) -> None:
    """Pod 0 publishes, its consumer redeems and spends 12 s in the connector's init before the first status write, and the pod is
    stopped while its finishes are still in flight (every reply is 0.2 s late): the licence is written as started, never given
    back, so the peer's waiter finds the marker and does not start the connector a second time."""
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "8")
    monkeypatch.setenv("CONNECTOR_RESUME_TAKEOVER_GRACE_SECONDS", "4")
    host, port, _ = redis_server
    ids = _ids(30)

    async def fault(world, proxies) -> None:
        await wait_for_publish(world)
        await world.shutdown(0)

    world = await run_leg(ids, **_fleet(host, port), fault=fault, limit=120, delay=0.2, consumer_init=12.0, run_seconds=0.5)
    _assert_once(world, ids)


@pytest.mark.parametrize("delay", [0.0, 0.05])
async def test_a_redeem_in_flight_is_never_given_back_unstarted(redis_server, delay: float) -> None:
    """The give-back and the redeem of one licence race through two clients: a redeemed licence is written as started, so a peer
    never acquires the connector afresh while the redeemed event starts it."""
    import random

    from tests.support.resume_proxy import DelayProxy

    host, port, _ = redis_server
    async with DelayProxy(host, port, delay=delay) as pa, DelayProxy(host, port, delay=delay) as pb:
        a, b = await _open("127.0.0.1", pa), await _open("127.0.0.1", pb)
        try:
            violations, redeemed = [], 0
            for i in range(80):
                cid, tok = f"race-{uuid.uuid4().hex[:8]}", f"t-{i}"
                assert (await a.claim(cid, tok, 1)).kind == "acquired"
                gap = random.uniform(0, 3 * max(delay, 0.005))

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
    assert not violations, f"{len(violations)} of 80 redeemed licences were given back unstarted"
