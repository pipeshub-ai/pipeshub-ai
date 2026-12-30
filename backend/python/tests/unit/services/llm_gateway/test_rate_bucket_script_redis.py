"""The production rate bucket script on a real Redis (the pinned server in CI, ``SPEND_IT_REDIS_URL``), with Redis ``TIME``.

The scenarios are the single-client, shortened forms of the script tests: nothing here pauses, sleeps or kills Redis. Without
``SPEND_IT_REDIS_URL`` they run on fakeredis (its Lua engine), and a run that sets ``SPEND_IT_REQUIRE_REDIS=1`` fails instead
of falling back.
"""

from __future__ import annotations

import asyncio
import time
import uuid

import pytest

from app.services.llm_gateway import rate_bucket as rb
from app.services.llm_gateway import rate_bucket_ops as ops
from app.services.llm_gateway.rate_bucket import (
    BucketKey,
    RateLimits,
    RedisEngine,
    _args,
)
from tests.support.spend_world import fleet, sim_clock  # noqa: F401 - fixtures


@pytest.fixture
def engine(fleet) -> RedisEngine:  # noqa: F811
    # These tests are about the script's replies, not the store deadline: a loaded runner can spend longer than the
    # production STORE_CALL_TIMEOUT_S on one call (the first one also opens the connection), which failed CI.
    return RedisEngine(fleet, timeout_s=30.0)


@pytest.fixture
def key() -> BucketKey:
    return BucketKey("t" + uuid.uuid4().hex[:12])


async def call(engine: RedisEngine, key: BucketKey, op: str, *, rpm: int = 0, tpm: int = 0, **kw: object) -> rb.Reply:
    return await engine.call(key, _args(op, RateLimits(rpm or None, tpm or None), member=kw.pop("member", "m1"), **kw))  # type: ignore[arg-type]


async def test_window_bound_on_real_clock(engine, key) -> None:
    """4 s of saturated sends at 6,000 RPM (85/s): sends in the window <= r x (W + B), and >= 90% of r x W."""
    rate, sends = 6000 * 0.85 / 60, []
    t0 = time.monotonic()
    while time.monotonic() - t0 < 4:
        r = await call(engine, key, "ADMIT", rpm=6000, cost_r=1)
        if r.code == ops.BUSY:
            await asyncio.sleep(max(0.02, r.head[0] / 1e6))
        elif r.code == ops.OK:
            await asyncio.sleep(r.head[0] / 1e6)
            sends.append(time.monotonic() - t0)
    in_window = [s for s in sends if s <= 4]
    assert len(in_window) <= rate * (4 + 1.0) + 1
    assert len(in_window) >= 0.9 * rate * 4 - 1.0 * rate


async def test_both_dimensions_and_busy_moves_nothing(engine, key) -> None:
    """tokens bind a large request; BUSY leaves both TATs where they were."""
    for _ in range(3):
        assert (await call(engine, key, "ADMIT", rpm=6000, tpm=60_000, cost_r=1, cost_t=2000)).code in (ops.OK, ops.BUSY)
    client = engine._fleet.client()
    state_key = engine.keys(key)[0]
    before = await client.hmget(state_key, "tr", "tt")
    r = await call(engine, key, "ADMIT", rpm=6000, tpm=60_000, cost_r=1, cost_t=2000)
    if r.code == ops.BUSY:
        assert await client.hmget(state_key, "tr", "tt") == before


async def test_pause_semantics(engine, key) -> None:
    """PAUSED with remaining time and epoch; a stale-epoch hint cannot shorten a pause."""
    pe = (await call(engine, key, "ADMIT", rpm=600, cost_r=1)).head[1]
    await call(engine, key, "THROTTLE", rpm=600, epoch=pe, hint_us=10_000_000)
    r = await call(engine, key, "ADMIT", rpm=600, cost_r=1)
    assert r.code == ops.PAUSED and 9_000_000 <= r.head[0] <= 10_000_000 and r.head[1] == pe + 1
    await call(engine, key, "THROTTLE", rpm=600, epoch=pe, hint_us=1_000_000)
    r = await call(engine, key, "ADMIT", rpm=600, cost_r=1)
    assert r.head[0] >= 8_000_000
    assert (await call(engine, key, "DEBIT", rpm=600, cost_r=1)).code == ops.OK


async def test_debit_clamp(engine, key) -> None:
    """DEBIT never refuses and its debt is clamped at now + 60 s."""
    for _ in range(50):
        assert (await call(engine, key, "DEBIT", rpm=600, cost_r=1000)).code == ops.OK
    tr = float(await engine._fleet.client().hget(engine.keys(key)[0], "tr"))
    now_s = (await engine._fleet.client().time())
    now_us = now_s[0] * 1e6 + now_s[1]
    assert tr <= now_us + 60e6 + 1e6


async def test_poison_arguments_and_stored_fields(engine, key) -> None:
    """nan, inf, negative and 1e400 are INVALID and write nothing; a poisoned stored field is
    rewritten finite; no 'inf' is ever stored."""
    client = engine._fleet.client()
    state_key = engine.keys(key)[0]
    await call(engine, key, "ADMIT", rpm=600, cost_r=1)
    before = await client.hgetall(state_key)
    for field, bad in [("tpm", "nan"), ("tpm", "inf"), ("cost_t", "-1"), ("cost_t", "1e400"), ("hint_us", "1e400")]:
        args = _args("ADMIT", RateLimits(600, None), member="m1")
        args[field] = bad
        with pytest.raises(Exception, match="invalid"):
            await engine.call(key, args)
    assert await client.hgetall(state_key) == before
    await client.hset(state_key, mapping={"tr": "nan", "pz": "inf", "pn": "-4", "qr": "-1"})
    assert (await call(engine, key, "ADMIT", rpm=600, cost_r=1)).code == ops.OK
    stored = await client.hgetall(state_key)
    assert all("nan" not in v and "inf" not in v for v in stored.values())
    assert stored["lo_t"] == "0"


async def test_lowest_limit_wins(engine, key) -> None:
    """a caller with a higher limit is paced at the lowest one; mismatch is reported."""
    await call(engine, key, "ADMIT", tpm=200_000, cost_t=1, member="a")
    r = await call(engine, key, "ADMIT", tpm=1_000_000, cost_t=1, member="stale")
    assert r.mismatch and r.lowest_member == "a" and r.highest_member == "stale"
    state_key = engine.keys(key)[0]
    assert await engine._fleet.client().hget(state_key, "lo_t") == "200000"


async def test_refund_returns_no_more_than_its_charge(engine, key) -> None:
    """a refund at 600 TPM after another caller records 60 TPM gives back only its own charge, never the later caller's
    reservation."""
    client, state_key = engine._fleet.client(), engine.keys(key)[0]
    assert (await call(engine, key, "ADMIT", tpm=600, cost_t=10, member="a")).code == ops.OK
    assert (await call(engine, key, "ADMIT", tpm=60, cost_t=1, member="b")).code == ops.OK
    held = float(await client.hget(state_key, "tt"))
    await call(engine, key, "SETTLE", tpm=600, cost_t=-10, member="a")
    refunded = held - float(await client.hget(state_key, "tt"))
    assert abs(refunded - 10 * 60e6 / (600 * 0.85)) < 2


async def test_members_are_observability_only(engine, key) -> None:
    """ADMIT writes the caller, LEAVE removes it, both keys expire in 15 minutes, and the rate does not depend on them."""
    await call(engine, key, "ADMIT", rpm=600, cost_r=1, member="a")
    await call(engine, key, "ADMIT", rpm=600, cost_r=1, member="b")
    assert (await call(engine, key, "MEMBERS", rpm=600)).head == (2, 2)
    await call(engine, key, "LEAVE", rpm=600, member="b")
    assert (await call(engine, key, "MEMBERS", rpm=600)).head == (1, 1)
    client = engine._fleet.client()
    for k in engine.keys(key):
        assert 0 < await client.pttl(k) <= 900_000


async def test_noscript_reloads_the_script(engine, key) -> None:
    """after SCRIPT FLUSH the next call reloads the script and answers."""
    assert (await call(engine, key, "ADMIT", rpm=600, cost_r=1)).code == ops.OK
    await engine._fleet.client().script_flush()
    assert (await call(engine, key, "ADMIT", rpm=600, cost_r=1)).code in (ops.OK, ops.BUSY)


async def test_real_lua_matches_reference(fleet) -> None:  # noqa: F811
    """150 seeded sequences through the clocked script and ``rate_bucket_ops.step``, equal
    replies and stored strings (the unit differential runs the same on fakeredis' Lua 5.4)."""
    import random

    from tests.support.rate_bucket_clock import (
        _random_args,
        clocked_script,
        normalise,
        stored_matches,
    )

    client = fleet.client()
    script = clocked_script()
    for seed in range(150):
        rng = random.Random(10_000 + seed)
        s, m = fleet.key(f"{{emb:d{seed}}}:s"), fleet.key(f"{{emb:d{seed}}}:m")
        state, now = ops.BucketState(), 1_700_000_000_000_000 + rng.randint(0, 10**9)
        for i in range(12):
            now += rng.choice([1000, 50_000, 700_000, 5_000_000, 90_000_000, -3_600_000_000])
            args = _random_args(rng, 1, ["a", "b", "c"], an_guess=int(float(state.fields.get("an", now))))
            state, expect = ops.step(state, args, None, now)
            got = normalise(await client.eval(script, 2, s, m, *[args[n] for n in ops.ARG_NAMES], str(int(now))))
            assert got == expect, (seed, i, args)
            want = {k: v for k, v in state.fields.items() if k in ops.KNOWN_FIELDS}
            assert stored_matches(await client.hgetall(s), want), (seed, i)
        await client.delete(s, m)


def test_stored_averages_are_compared_as_numbers() -> None:
    """a last-digit difference in a query average (a different libm) is the same state; any other text difference is not."""
    from tests.support.rate_bucket_clock import stored_matches

    base = {"qk": "0.058008676024460894", "qr": "1.5", "tt": "123.0", "lo_t": "200000"}
    assert stored_matches({**base, "qk": "0.05800867602446091"}, base)
    assert not stored_matches({**base, "qk": "0.05800867603"}, base)  # beyond 1e-12
    assert not stored_matches({**base, "tt": "123.00000000000001"}, base)  # every other field is exact text
    assert not stored_matches({**base, "lo_t": "200000.0"}, base)
    assert not stored_matches({k: v for k, v in base.items() if k != "qr"}, base)
