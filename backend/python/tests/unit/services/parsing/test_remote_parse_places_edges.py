"""Edge cases of the remote parse places: a burst of 429s, 429s without end, the width bound under random clocks, cancellation and
cuts under waiters, the priority waiter after growth, and a provider throttle mixed with the parsing service's."""
from __future__ import annotations

import asyncio
import os
import random

import pytest

from app.services.parsing.remote_concurrency import (
    GROW_INTERVAL_SECONDS,
    THROTTLE_COOLDOWN_SECONDS,
    RemoteParseSlots,
)
from tests.support.eventually import until

SEED = int(os.environ.get("PARSE_PLACES_SEED", "918273"))


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_burst_of_429s_cuts_once():
    c = _Clock(); s = RemoteParseSlots(150, clock=c)
    for i in range(10_000):
        c.now = i * 0.0004  # 10k 429s inside 4 s
        s.on_throttled()
    assert s.limit == 112


def test_429_forever_floors_at_one_and_never_grows():
    c = _Clock(); s = RemoteParseSlots(150, clock=c)
    seen = []
    for i in range(2000):
        c.now = i * 1.0
        s.on_throttled()
        seen.append(s.limit)
    assert min(seen) == 1 and seen[-1] == 1
    assert max(seen[100:]) == 1


@pytest.mark.asyncio
async def test_429_forever_work_still_drains():
    c = _Clock(); s = RemoteParseSlots(8, clock=c)
    for _ in range(80):
        c.now += THROTTLE_COOLDOWN_SECONDS - 1.0
        s.on_throttled()
    assert s.limit == 1
    done = 0

    async def job():
        nonlocal done
        assert await s.acquire(30.0)
        try:
            await asyncio.sleep(0)
            s.on_throttled()  # every call is answered 429 too
            done += 1
        finally:
            s.release()

    await asyncio.wait_for(asyncio.gather(*(job() for _ in range(50))), 20)
    assert done == 50 and s.in_use == 0


def test_regrowth_never_exceeds_size_random():
    rng = random.Random(SEED)
    for size in (1, 2, 3, 7, 16, 150, 1000):
        c = _Clock(); s = RemoteParseSlots(size, clock=c)
        for _ in range(5000):
            c.now += rng.choice([0.01, 0.5, 1.0, 4.9, 5.0, 5.1, 30.0, 3600.0])
            if rng.random() < 0.3:
                s.on_throttled()
            assert 1 <= s.limit <= size


@pytest.mark.asyncio
async def test_concurrent_acquire_release_cancel_throttle_invariants():
    """Fresh seed: many tasks acquire with random timeouts, get cancelled, throttle; in_use never exceeds the
    limit at admission and returns to 0; nothing leaks."""
    rng = random.Random(SEED + 1)
    c = _Clock(); s = RemoteParseSlots(12, clock=c)
    holders = 0
    max_over = 0

    async def job():
        nonlocal holders, max_over
        ok = await s.acquire(rng.choice([None, 0.0, 0.05, 2.0]), priority=rng.random() < 0.2)
        if not ok:
            return
        holders += 1
        try:
            assert s.in_use >= holders  # granted-but-not-resumed waiters count in in_use
            await asyncio.sleep(rng.random() * 0.01)
            if rng.random() < 0.2:
                s.on_throttled()
        finally:
            holders -= 1
            s.release()

    async def clock_driver():
        for _ in range(200):
            c.now += rng.choice([0.5, 5.0, 6.0])
            await asyncio.sleep(0.002)

    tasks = [asyncio.create_task(job()) for _ in range(400)]
    driver = asyncio.create_task(clock_driver())
    assert await until(lambda: s.in_use > 0)
    for t in rng.sample(tasks, 80):
        t.cancel()
    await asyncio.wait_for(asyncio.gather(*tasks, driver, return_exceptions=True), 30)
    for t in tasks:
        if not t.cancelled() and t.exception() is not None:
            raise t.exception()
    assert s.in_use == 0 and holders == 0
    assert not s._waiters


@pytest.mark.asyncio
async def test_admission_never_exceeds_limit_when_cut_under_waiters():
    c = _Clock(); s = RemoteParseSlots(10, clock=c)
    for _ in range(10):
        assert await s.acquire(0)
    waiters = [asyncio.create_task(s.acquire(10.0)) for _ in range(10)]
    await asyncio.sleep(0)
    s.on_throttled()  # 10 -> 7
    for _ in range(4):
        s.release()  # 6 in use, limit 7: one waiter may enter
    assert await until(lambda: sum(w.done() for w in waiters) == 1)
    assert s.in_use == 7
    for w in waiters:
        w.cancel()
    await asyncio.gather(*waiters, return_exceptions=True)
    assert s.in_use == 7


@pytest.mark.asyncio
async def test_priority_waiter_still_first_after_growth():
    c = _Clock(); s = RemoteParseSlots(2, clock=c)
    c.now = 0; s.on_throttled()  # 2 -> 1
    assert await s.acquire(0)
    order = []

    async def w(name, prio):
        assert await s.acquire(30.0, priority=prio)
        order.append(name)

    bulk = [asyncio.create_task(w(f"b{i}", False)) for i in range(3)]
    await asyncio.sleep(0)
    pr = asyncio.create_task(w("p", True))
    await asyncio.sleep(0)
    c.now += GROW_INTERVAL_SECONDS  # 1 -> 2, no release
    await asyncio.wait_for(pr, 5)
    assert order == ["p"]
    for t in bulk:
        t.cancel()
    await asyncio.gather(*bulk, return_exceptions=True)


# -- mixed provider + parsing-service throttles (uses the implementer's rig) ---------------------------------------------
from app.services.parsing.remote_concurrency import remote_parse_places, reset_remote_parse_slots  # noqa: E402
from .test_remote_parse_places import _client, _parse_through_429s  # noqa: E402
from tests.unit.services.resource_governor.test_record_concurrency_wiring import (  # noqa: E402,F401
    HEAVY,
    _throttled,
    _warm,
    rig_factory,
)


@pytest.mark.asyncio
async def test_mixed_provider_and_parsing_throttles(monkeypatch, rig_factory):  # noqa: F811
    monkeypatch.setenv("USE_PARSING_SERVICE", "true")
    monkeypatch.setenv("PARSING_SERVICE_CONCURRENCY", "150")
    reset_remote_parse_slots()
    try:
        rig = rig_factory()
        await _warm(rig)
        await rig.backlog(HEAVY)
        start = rig.limit(HEAVY)
        await _parse_through_429s(_client(), 5)
        await _throttled(rig, "llm_gateway")
        await _parse_through_429s(_client(), 5)
        await rig.tick()
        assert rig.limit(HEAVY) == start * 3 // 4, "one cut, from the provider only"
        assert remote_parse_places() == 112, "parsing 429s cut the places once in the 5 s window"
        assert "ParsingService" not in (rig.feedback.drain().throttles or {})
    finally:
        reset_remote_parse_slots()
