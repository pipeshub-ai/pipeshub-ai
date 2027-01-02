"""The shared window of indexing model calls: its rules, its failure modes, and simulated providers."""

import asyncio
import contextlib
import heapq
import logging
from collections import deque
from types import SimpleNamespace

import httpx
import pytest

from app.services.llm_gateway import llm_window as mod
from app.services.llm_gateway import llm_window_lua as lua
from app.services.llm_gateway import wire
from app.services.llm_gateway.fleet_redis import FleetRedis
from app.services.llm_gateway.gateway import (
    LLMGateway,
    ProviderUnavailableError,
    llm_job,
)
from app.services.llm_gateway.limiter import CrossLoopSemaphore
from app.services.llm_gateway.llm_window import (
    LLMWindow,
    StageSlots,
    Ticket,
    WindowBusy,
)
from app.services.llm_gateway.rate_hints import RateHints
from app.services.messaging import consumer_concurrency as cc
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.utils import concurrency
from tests.support.broker_consumers import kafka_consumer, redis_consumer
from tests.support.eventually import until
from tests.support.log_capture import logged_line
from tests.support.spend_world import SimClock

PK = "pk0"


def _window(fleet: FleetRedis | None, *, start: int = 4, cap: int = 16, mode: mod.Mode = "on", **kw: object) -> LLMWindow:
    return LLMWindow(start, cap=cap, mode=mode, fleet=lambda: fleet, **kw)  # type: ignore[arg-type]


def _ticket(status: int | None = 200, hints: RateHints | None = None, retry_after: float | None = None) -> Ticket:
    seen = wire.WireOutcome(sent=True, status=status, requests=1, statuses=[status] if status else [])
    seen.rate_hints, seen.retry_after = hints, retry_after
    return Ticket(seen=seen)


async def _ask(w: LLMWindow, fleet: FleetRedis, token: str, tokens: int = 100, pk: str = PK) -> tuple[int, int, int, int]:
    return tuple(int(x) for x in await w._run(fleet, lua.ACQUIRE, pk, token, 660_000, tokens, "0"))  # type: ignore[return-value]


async def _limit(w: LLMWindow, fleet: FleetRedis, pk: str = PK) -> int:
    await w._settle(fleet, pk, "absent", Ticket(), 0, 0.0)
    return w._seen[pk].limit


async def _fill(w: LLMWindow, fleet: FleetRedis, prefix: str) -> list[str]:
    """Take every place there is, and be refused once (which is what shows that calls are waiting)."""
    held = []
    while (await _ask(w, fleet, token := f"{prefix}{len(held)}"))[0]:
        held.append(token)
    return held


async def _clean_round(w: LLMWindow, fleet: FleetRedis, clock: SimClock, prefix: str, seconds: float = 61) -> None:
    held = await _fill(w, fleet, prefix)
    clock.advance_s(seconds)
    await _fill(w, fleet, prefix + "x")
    for token in held:
        await w._settle(fleet, PK, token, _ticket(), 100, 5.0)


async def test_it_starts_at_the_fixed_default_and_grows_one_step_a_clean_minute(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet)
    assert len(await _fill(w, fleet, "a")) == 4
    for i in range(4):
        await w._settle(fleet, PK, f"a{i}", _ticket(), 100, 5.0)
    assert await _limit(w, fleet) == 4  # not a minute yet
    await _clean_round(w, fleet, sim_clock, "b")
    assert await _limit(w, fleet) == 5


async def test_it_does_not_grow_while_nothing_waits_or_past_the_cap(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, cap=5)
    for i in range(5):
        assert (await _ask(w, fleet, f"idle{i}"))[0]
        sim_clock.advance_s(61)
        await w._settle(fleet, PK, f"idle{i}", _ticket(), 100, 5.0)
    assert await _limit(w, fleet) == 4
    for i in range(4):
        await _clean_round(w, fleet, sim_clock, f"r{i}")
    assert await _limit(w, fleet) == 5


async def test_one_burst_of_refusals_is_one_cut_then_it_holds_and_stays_below(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, start=8)
    held = await _fill(w, fleet, "a")
    assert len(held) == 8
    sim_clock.advance_s(5)
    for token in held:
        await w._settle(fleet, PK, token, _ticket(429, retry_after=7), 100, 1.0)
    assert await _limit(w, fleet) == 4
    granted, wait, _, _ = await _ask(w, fleet, "early")
    assert (granted, wait) == (0, 7000)
    sim_clock.advance_s(8)
    for i in range(9):
        await _clean_round(w, fleet, sim_clock, f"h{i}")
    assert await _limit(w, fleet) == 4  # held for ten minutes
    for i in range(12):
        await _clean_round(w, fleet, sim_clock, f"g{i}")
    assert await _limit(w, fleet) == 7  # the level below the refused one
    sim_clock.advance_s(3600)
    await _clean_round(w, fleet, sim_clock, "z")
    assert await _limit(w, fleet) == 8


async def test_a_key_refused_at_one_call_is_spaced_out(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, start=1)
    assert (await _ask(w, fleet, "a"))[0]
    sim_clock.advance_s(1)
    await w._settle(fleet, PK, "a", _ticket(429, retry_after=0), 100, 1.0)
    assert (await _ask(w, fleet, "b"))[0]
    await w._settle(fleet, PK, "b", _ticket(None), 0, 0.0)
    granted, wait, limit, _ = await _ask(w, fleet, "c")
    assert (granted, limit) == (0, 1) and 0 < wait <= 2000


async def test_little_left_of_a_stated_limit_cuts_before_any_refusal(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet)
    assert (await _ask(w, fleet, "a"))[0]
    sim_clock.advance_s(5)
    await w._settle(fleet, PK, "a", _ticket(hints=RateHints(6000, None, 0.02, 30)), 100, 5.0)
    assert await _limit(w, fleet) == 2
    granted, wait, _, _ = await _ask(w, fleet, "b")
    assert (granted, wait) == (0, 30_000)


async def test_keys_do_not_share_a_window(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet)
    assert (await _ask(w, fleet, "a"))[0]
    sim_clock.advance_s(1)
    await w._settle(fleet, PK, "a", _ticket(429), 100, 1.0)
    assert await _limit(w, fleet) == 2
    assert await _limit(w, fleet, "other") == 4
    assert (await _ask(w, fleet, "b", pk="other"))[0]


async def test_two_processes_share_one_window_and_a_crash_gives_its_places_back(fleet: FleetRedis, sim_clock: SimClock) -> None:
    one, two = _window(fleet), _window(fleet)
    for i in range(4):
        assert (await _ask(one if i % 2 else two, fleet, f"p{i}"))[0]
    assert not (await _ask(one, fleet, "more"))[0]
    sim_clock.advance_s(661)
    assert (await _ask(two, fleet, "after"))[0]


# -- the slot itself --


async def test_a_cancelled_call_gives_its_place_back(fleet: FleetRedis) -> None:
    w = _window(fleet, start=1, cap=1)
    fallback = CrossLoopSemaphore(4)
    entered = asyncio.Event()

    async def hold() -> None:
        async with w.slot(PK, 10, fallback.slot):
            entered.set()
            await asyncio.sleep(60)

    first = asyncio.create_task(hold())
    await entered.wait()
    waiting = asyncio.create_task(hold())
    await until(lambda: w._seen[PK].waiting == 1)
    assert w.remaining() == 0
    for task in (waiting, first):
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert (await _ask(w, fleet, "next"))[0]
    assert w._seen[PK].waiting == 0 and fallback.in_use == 0


@pytest.mark.parametrize("mode", ["on", "observe"])
async def test_an_unreadable_redis_falls_back_to_the_fixed_cap(mode: mod.Mode) -> None:
    def broken() -> object:
        raise ConnectionError("down")

    w = _window(FleetRedis(broken), mode=mode)
    fallback = CrossLoopSemaphore(4)
    async with w.slot(PK, 10, fallback.slot):
        assert fallback.in_use == 1
    assert fallback.in_use == 0


async def test_observe_keeps_the_fixed_cap_and_still_learns(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, mode="observe")
    fallback = CrossLoopSemaphore(4)
    async with w.slot(PK, 10, fallback.slot) as ticket:
        assert fallback.in_use == 1
        sim_clock.advance_s(1)
        ticket.seen = _ticket(429).seen
    assert await _limit(w, fleet) == 2
    async with w.slot(PK, 10, fallback.slot):  # refused by the window, admitted all the same
        assert fallback.in_use == 1


async def test_the_gateway_feeds_the_window_from_the_wire(fleet: FleetRedis) -> None:
    w = _window(fleet)
    gateway = LLMGateway(4, window=w)

    async def call() -> str:
        wire.note_request_sent()
        wire.note_response(200)
        wire.note_rate_hints({"x-ratelimit-limit-requests": "120"})
        return "ok"

    assert await gateway.call(call, provider="p", credential="c") == "ok"
    (pk,) = w._seen
    state = await fleet.client().hgetall(fleet.key(f"llmw:{{{pk}}}:state"))
    assert float(state["rreq"]) == pytest.approx(60 / 60_000)  # half of the stated 120 a minute
    assert gateway.limiter.in_use == 0 and "window" in gateway.stats()


def test_without_a_window_the_gateway_is_the_fixed_cap() -> None:
    gateway = LLMGateway(4)
    assert gateway.stats()["limit"] == 4 and "window" not in gateway.stats()


# -- configuration --


@pytest.mark.parametrize(
    ("env", "redis_mode", "expected"),
    [
        ({}, "standalone", "off"),
        ({mod.MODE_ENV: "ON"}, "standalone", "on"),
        ({mod.MODE_ENV: "observe"}, "cluster", "observe"),
        ({mod.MODE_ENV: "yes"}, "standalone", "off"),
        ({mod.MODE_ENV: "on", "INDEXING_LLM_MAX_CONCURRENCY": "6"}, "standalone", "off"),
        ({mod.MODE_ENV: "on", "INDEXING_LLM_MAX_CONCURRENCY": ""}, "standalone", "on"),
        ({mod.MODE_ENV: "on", "MAX_CONCURRENT_INDEXING_LLM_CALLS": "6"}, "standalone", "off"),
        ({mod.MODE_ENV: "on"}, "postgres", "off"),
        ({mod.MODE_ENV: "on"}, "inprocess", "off"),
    ],
)
def test_configured_mode(monkeypatch: pytest.MonkeyPatch, env: dict[str, str], redis_mode: str, expected: str) -> None:
    for name in (mod.MODE_ENV, *mod._FIXED_ENVS):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("app.services.redis.connection_provider_factory.default_redis_mode", lambda: redis_mode)
    assert mod.configured_mode() == expected


# -- the stage consumers --


async def test_stage_slots_follow_the_widest_window(fleet: FleetRedis) -> None:
    w = _window(fleet)
    slots = StageSlots(4, w)
    await slots.refresh()
    assert slots() == 4
    await w._publish(fleet, "low", 1)
    await slots.refresh()
    assert slots() == 2  # jobs do not sit in slots the model has no room for
    await w._publish(fleet, "high", 11)
    await slots.refresh()
    assert slots() == 11
    await fleet.client().hset(fleet.key(mod.LIMITS_KEY), "high", "11:1000")  # long ago
    await slots.refresh()
    assert slots() == 2
    await fleet.client().delete(fleet.key(mod.LIMITS_KEY))
    await slots.refresh()
    assert slots() == 4


async def test_a_stage_consumer_admits_more_jobs_when_its_size_grows() -> None:
    size = [2]
    host = SimpleNamespace(
        stage_admission=cc.StageAdmission(stage="classify", limit=2, workers=3, live_limit=lambda: size[0]),
        governor=None, priority_lane=None, indexing_semaphore=None,
    )
    host.indexing_semaphore = cc.index_semaphore(host)  # type: ignore[arg-type]
    assert isinstance(host.indexing_semaphore, CrossLoopSemaphore) and host.indexing_semaphore.limit == 2
    size[0] = 5
    assert host.stage_admission.permits == 5 and host.stage_admission.lease_limit == 5
    admitted = [await cc.acquire_index_slot(host, None) for _ in range(5)]  # type: ignore[arg-type]
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(cc.acquire_index_slot(host, None), 0.05)  # type: ignore[arg-type]
    size[0] = 1
    for one in admitted:
        cc.release_admission(one)
    kept = await cc.acquire_index_slot(host, None)  # type: ignore[arg-type]
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(cc.acquire_index_slot(host, None), 0.05)  # type: ignore[arg-type]
    cc.release_admission(kept)
    fixed = SimpleNamespace(
        stage_admission=cc.StageAdmission(stage="classify", limit=2, workers=3), governor=None, priority_lane=None
    )
    assert fixed.stage_admission.permits == 2 and fixed.stage_admission.lease_limit == 6
    assert isinstance(cc.index_semaphore(fixed), asyncio.Semaphore)  # type: ignore[arg-type]


@pytest.mark.parametrize("build", [kafka_consumer, redis_consumer])
async def test_a_broker_consumer_builds_a_semaphore_it_can_resize(build) -> None:
    consumer, _ = build()
    consumer.governor = None  # a stage consumer has none
    size = [3]
    consumer.stage_admission = cc.StageAdmission(stage="classify", limit=2, live_limit=lambda: size[0])
    consumer._on_worker_loop_started(asyncio.get_running_loop())
    assert isinstance(consumer.indexing_semaphore, CrossLoopSemaphore) and consumer.indexing_semaphore.limit == 3
    size[0] = 6
    cc.release_admission(await cc.acquire_index_slot(consumer, None))
    assert consumer.indexing_semaphore.limit == 6


def test_the_postgres_consumer_reads_the_live_size() -> None:
    consumer = object.__new__(PgMessagingConsumer)
    size = [3]
    consumer.stage_admission = cc.StageAdmission(stage="classify", limit=2, live_limit=lambda: size[0])
    assert consumer._concurrency() == 3
    size[0] = 6
    assert consumer._concurrency() == 6


# -- what the review found --


class _FlakyClient:
    """A Redis client that fails on demand: before the script runs, or after it (a lost reply)."""

    def __init__(self, inner: object) -> None:
        self.inner, self.fail = inner, ""

    async def eval(self, *args: object) -> object:
        if self.fail == "before":
            raise ConnectionError("down")
        reply = await self.inner.eval(*args)  # type: ignore[attr-defined]
        if self.fail == "after":
            raise TimeoutError
        return reply

    def __getattr__(self, name: str) -> object:
        return getattr(self.inner, name)


@pytest.mark.parametrize("when", ["acquire", "settle"])
async def test_a_redis_hiccup_does_not_leave_places_taken(fleet: FleetRedis, sim_clock: SimClock, when: str) -> None:
    flaky = _FlakyClient(fleet.client())
    shaky = FleetRedis(lambda: flaky, fleet.namespace, clock_ms=fleet.clock_ms)

    async def brief(_: float) -> None:
        await asyncio.sleep(0.01)

    w = _window(shaky, sleep=brief)
    fallback = CrossLoopSemaphore(4)
    flaky.fail = "after" if when == "acquire" else ""
    for _ in range(4):
        async with w.slot(PK, 10, fallback.slot) as ticket:
            ticket.seen = _ticket().seen
            if when == "settle":
                flaky.fail = "before"
        if when == "settle":
            flaky.fail = ""
    flaky.fail = ""
    await until(lambda: not w._releases)
    assert await fleet.client().zcard(fleet.key(f"llmw:{{{PK}}}:leases")) == 0
    assert not w._releases


async def test_a_wait_too_long_for_the_job_pauses_it_instead(fleet: FleetRedis) -> None:
    w = _window(fleet, start=1, cap=1)
    fallback = CrossLoopSemaphore(4)
    async with w.slot(PK, 10, fallback.slot):
        with pytest.raises(WindowBusy):
            async with w.slot(PK, 10, fallback.slot, max_wait_s=0.1):
                pytest.fail("admitted past the cap")
    async with w.slot(PK, 10, fallback.slot, max_wait_s=0.1):
        assert w._seen[PK].waiting == 0


async def test_the_gateway_reports_a_full_window_as_nothing_sent(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.llm_gateway.gateway.MAX_WAIT_JOB_S", 0.1)
    gateway = LLMGateway(4, window=_window(fleet, start=1, cap=1))
    called = []
    started, finish = asyncio.Event(), asyncio.Event()

    async def call() -> str:
        called.append(1)
        started.set()
        await finish.wait()
        return "ok"

    first = asyncio.create_task(gateway.call(call, provider="p", credential="c"))
    await started.wait()
    with llm_job("job"), pytest.raises(ProviderUnavailableError) as refused:
        await gateway.call(call, provider="p", credential="c")
    assert refused.value.sent is False and refused.value.retry_after == mod.BUSY_RETRY_AFTER_S and not refused.value.chargeable
    finish.set()
    assert await first == "ok" and called == [1]


async def test_learned_spacing_relaxes_for_one_call_at_a_time(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, start=1)
    for i in range(5):
        while not (await _ask(w, fleet, f"r{i}"))[0]:
            sim_clock.advance_s(1)
        sim_clock.advance_s(1)
        await w._settle(fleet, PK, f"r{i}", _ticket(429, retry_after=0), 100, 1.0)
    state = fleet.key(f"llmw:{{{PK}}}:state")
    assert float(await fleet.client().hget(state, "lgap")) >= 8000
    for i in range(400):
        while not (await _ask(w, fleet, f"s{i}"))[0]:
            sim_clock.advance_s(1)
        sim_clock.advance_s(0.5)
        await w._settle(fleet, PK, f"s{i}", _ticket(), 100, 0.5)
    assert float(await fleet.client().hget(state, "lgap")) == 0


async def test_a_rate_no_longer_stated_is_dropped(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet)
    assert (await _ask(w, fleet, "a"))[0]
    sim_clock.advance_s(5)
    await w._settle(fleet, PK, "a", _ticket(hints=RateHints(10, None, 0.9, 60)), 100, 5.0)
    assert (await _ask(w, fleet, "b"))[0] and not (await _ask(w, fleet, "c"))[0]
    sim_clock.advance_s(3700)
    assert (await _ask(w, fleet, "d"))[0] and (await _ask(w, fleet, "e"))[0]


async def test_a_call_that_sent_nothing_gives_its_turn_back(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet)
    assert (await _ask(w, fleet, "a"))[0]
    sim_clock.advance_s(5)
    await w._settle(fleet, PK, "a", _ticket(hints=RateHints(12, None, 0.9, 60)), 100, 5.0)
    assert (await _ask(w, fleet, "b"))[0]
    await w._settle(fleet, PK, "b", Ticket(), 100, 0.0)
    assert (await _ask(w, fleet, "c"))[0]
    assert not (await _ask(w, fleet, "d"))[0]


async def test_a_long_wait_after_the_grant_renews_the_lease(fleet: FleetRedis, sim_clock: SimClock) -> None:
    now = [0.0]
    w = _window(fleet, start=1, monotonic=lambda: now[0])
    async with w.slot(PK, 10, CrossLoopSemaphore(4).slot) as ticket:
        sim_clock.advance_s(400)
        now[0] = 400.0
        await ticket.begin(_ticket().seen)  # type: ignore[arg-type]
        sim_clock.advance_s(400)
        assert not (await _ask(w, fleet, "other"))[0]


async def test_a_model_no_hook_can_see_grows_and_is_cut_all_the_same(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet)
    held = await _fill(w, fleet, "a")
    sim_clock.advance_s(61)
    await _fill(w, fleet, "b")
    for token in held:
        await w._settle(fleet, PK, token, Ticket(seen=wire.WireOutcome(), succeeded=True), 100, 5.0)
    assert await _limit(w, fleet) == 5
    assert (await _ask(w, fleet, "c"))[0]
    sim_clock.advance_s(1)
    await w._settle(fleet, PK, "c", Ticket(seen=wire.WireOutcome(), throttled=True), 100, 1.0)
    assert await _limit(w, fleet) == 2


async def test_a_streamed_call_takes_a_place_in_the_window(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    w = _window(fleet, start=1, cap=1)
    monkeypatch.setattr(mod, "process_window", lambda: w)
    async with concurrency.indexing_llm_slot("p", "c", 100):
        (pk,) = w._seen
        assert w._seen[pk].in_use == 1 and concurrency.indexing_llm_slots_remaining() == 0
    assert await _limit(w, fleet, pk) == 1 and w._seen[pk].in_use == 0
    monkeypatch.setattr(mod, "process_window", lambda: None)
    before = concurrency.indexing_llm_slots_remaining()
    async with concurrency.indexing_llm_slot("p", "c", 100):
        assert concurrency.indexing_llm_slots_remaining() == before - 1


async def test_headers_reach_the_window_through_a_real_http_client(
    fleet: FleetRedis, caplog: pytest.LogCaptureFixture
) -> None:
    headers = {"X-RateLimit-Limit-Requests": "200", "X-RateLimit-Remaining-Requests": "199"}
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, headers=headers, json={})))
    wire.install_wire_hook(client)
    w = _window(fleet, mode="observe")
    gateway = LLMGateway(4, window=w)
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            await gateway.call(lambda: client.get("http://model.test/v1"), provider="p", credential="c", hooked=True)
    await client.aclose()
    assert logged_line(caplog.records, logging.INFO, "llm_window.limits_stated").requests_per_minute == 200  # type: ignore[attr-defined]


async def test_a_backlog_of_stage_jobs_alone_grows_the_window(fleet: FleetRedis, sim_clock: SimClock) -> None:
    """The stage admits only as many jobs as the window, so none of them ever finds it full."""
    w = _window(fleet)
    slots = StageSlots(4, w)
    sizes = []
    for minute in range(40):
        jobs = [f"m{minute}-{i}" for i in range(slots())]
        assert all([(await _ask(w, fleet, job))[0] for job in jobs])
        sim_clock.advance_s(1)
        await w._settle(fleet, PK, jobs[0], _ticket(429 if minute == 3 else 200, retry_after=0), 100, 1.0)
        sim_clock.advance_s(59)
        for job in jobs[1:]:
            await w._settle(fleet, PK, job, _ticket(), 100, 60.0)
        await slots.refresh()
        sizes.append(slots())
    assert sizes[2] == 7 and sizes[3] == 3  # 4, 5, 6, 7, then a cut
    assert sizes[-1] > 4


async def test_a_lone_caller_does_not_grow_a_window_of_one(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, start=1)
    for i in range(5):
        assert (await _ask(w, fleet, f"a{i}"))[0]
        sim_clock.advance_s(61)
        await w._settle(fleet, PK, f"a{i}", _ticket(), 100, 61.0)
    assert await _limit(w, fleet) == 1


async def test_a_stated_rate_under_one_a_minute_is_kept_until_it_rises(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet)
    slow, fast = RateHints(0.1, None, 0.9, 60), RateHints(60, None, 0.9, 60)
    for token in ("a", "b"):
        assert (await _ask(w, fleet, token))[0]
        await w._settle(fleet, PK, token, _ticket(hints=slow), 100, 1.0)
    granted, wait, _, _ = await _ask(w, fleet, "c")
    assert (granted, wait) == (0, 1_200_000)  # half of one in ten minutes
    await w._settle(fleet, PK, "late", _ticket(hints=fast), 100, 1.0)
    granted, wait, _, _ = await _ask(w, fleet, "c")
    assert granted == 0 and wait <= 2000


async def test_an_oversized_estimate_does_not_hold_the_key_for_hours(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet)
    assert (await _ask(w, fleet, "a"))[0]
    await w._settle(fleet, PK, "a", _ticket(hints=RateHints(None, 1000, 0.9, 60)), 100, 1.0)
    assert (await _ask(w, fleet, "big", 100_000))[0]
    granted, wait, _, _ = await _ask(w, fleet, "b")
    assert (granted, wait) == (0, 120_000)


async def test_an_unsent_call_does_not_give_back_a_later_calls_turn(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet)
    assert (await _ask(w, fleet, "a"))[0]
    await w._settle(fleet, PK, "a", _ticket(hints=RateHints(120, None, 0.9, 60)), 100, 5.0)  # one a second
    assert (await _ask(w, fleet, "b"))[0]
    sim_clock.advance_s(1)
    assert (await _ask(w, fleet, "c"))[0]
    await w._settle(fleet, PK, "b", Ticket(), 100, 0.0)
    granted, wait, _, _ = await _ask(w, fleet, "d")
    assert (granted, wait) == (0, 1000)


async def test_each_stated_rate_expires_on_its_own(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet)
    await w._settle(fleet, PK, "a", _ticket(hints=RateHints(600, 1000, 0.9, 60)), 100, 1.0)
    for i in range(3):
        sim_clock.advance_s(1500)
        await w._settle(fleet, PK, f"b{i}", _ticket(hints=RateHints(600, None, 0.9, 60)), 100, 1.0)
    state = await fleet.client().hgetall(fleet.key(f"llmw:{{{PK}}}:state"))
    assert "rreq" in state and "rtok" not in state


async def test_the_wait_for_a_process_wide_place_ends_too(fleet: FleetRedis) -> None:
    w = _window(fleet, cap=1)
    async with w._total.slot(), w._total.slot():
        with pytest.raises(WindowBusy):
            async with w.slot(PK, 10, CrossLoopSemaphore(4).slot, max_wait_s=0.1):
                pytest.fail("admitted past the process-wide limit")
    assert await fleet.client().zcard(fleet.key(f"llmw:{{{PK}}}:leases")) == 0


async def test_a_shrunk_stage_does_not_hand_a_freed_place_to_a_waiting_job() -> None:
    size = [4]
    host = SimpleNamespace(
        stage_admission=cc.StageAdmission(stage="classify", limit=4, live_limit=lambda: size[0]),
        governor=None, priority_lane=None, indexing_semaphore=None,
    )
    host.indexing_semaphore = cc.index_semaphore(host)  # type: ignore[arg-type]
    held = [await cc.acquire_index_slot(host, None) for _ in range(4)]  # type: ignore[arg-type]
    waiting = asyncio.create_task(cc.acquire_index_slot(host, None))  # type: ignore[arg-type]
    await until(lambda: host.indexing_semaphore.waiting == 1)
    size[0] = 2
    for one in held[:2]:
        cc.release_admission(one)
    assert host.indexing_semaphore.waiting == 1 and host.indexing_semaphore.in_use == 2
    cc.release_admission(held[2])
    cc.release_admission(await waiting)
    cc.release_admission(held[3])
    assert host.indexing_semaphore.in_use == 0


class _Leases:
    """A lease store that is full once, while the live size shrinks."""

    def __init__(self, size: list[int]) -> None:
        self.size, self.asked = size, []

    async def try_acquire(self, _pool: str, _owner: str, limit: int, _ttl: float) -> bool:
        self.asked.append(limit)
        self.size[0] = 2
        return len(self.asked) > 1


async def test_a_waiting_job_asks_for_the_lease_at_the_size_of_now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cc, "_backoff_delay", lambda *_: 0.0)
    size = [4]
    leases = _Leases(size)
    stage = cc.StageAdmission(stage="classify", limit=4, live_limit=lambda: size[0])
    host = SimpleNamespace(concurrency_manager=leases, running=True, stage_admission=stage, _distributed_log_times={})
    assert await cc.acquire_distributed_slot(host, stage.lease_pool, "me", 4)  # type: ignore[arg-type]
    assert leases.asked == [4, 2]
    leases.asked.clear()
    assert await cc.acquire_distributed_slot(host, "record:1", "me", 1)  # type: ignore[arg-type]
    assert leases.asked == [1, 1]


async def test_a_waiting_postgres_job_asks_for_the_lease_at_the_size_of_now(monkeypatch: pytest.MonkeyPatch) -> None:
    size = [4]
    consumer = object.__new__(PgMessagingConsumer)
    consumer.stage_admission = cc.StageAdmission(stage="classify", limit=4, live_limit=lambda: size[0])
    consumer.concurrency_manager = leases = _Leases(size)  # type: ignore[assignment]
    consumer.config = SimpleNamespace(client_id="c")  # type: ignore[assignment]
    monkeypatch.setattr(PgMessagingConsumer, "_visibility_s", 60)
    consumer.running, consumer._leases = True, set()
    consumer.lease_meter = SimpleNamespace(immediate=lambda _: None, entered=lambda _: 1, left=lambda _: None)  # type: ignore[assignment]
    assert await consumer._take_slot(None) is not None  # type: ignore[arg-type]
    assert leases.asked == [4, 2]


async def test_a_call_whose_place_expired_while_it_waited_is_not_sent(
    fleet: FleetRedis, sim_clock: SimClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    w = _window(fleet, monotonic=lambda: now[0])
    gateway = LLMGateway(4, window=w)

    @contextlib.asynccontextmanager
    async def slow_member_slot(*_: object, **__: object):  # noqa: ANN202
        now[0] += 700
        sim_clock.advance_s(700)
        assert (await _ask(w, fleet, "another", pk=next(iter(w._seen))))[0]
        yield

    async def call() -> str:
        pytest.fail("sent without a place")

    monkeypatch.setattr(gateway, "_member_slot", slow_member_slot)
    with pytest.raises(ProviderUnavailableError) as refused:
        await gateway.call(call, provider="p", credential="c")
    assert refused.value.sent is False


async def test_a_cancelled_trial_keeps_its_place_until_its_request_ends(
    fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = _window(fleet)
    gateway = LLMGateway(4, window=w, failure_threshold=1, cooldown_seconds=0)
    monkeypatch.setattr(gateway, "_fleet", lambda: None)  # the per-process breaker's trial
    gateway.breaker("p").record_failure()
    started, answer = asyncio.Event(), asyncio.Event()

    async def call() -> str:
        wire.note_request_sent()
        started.set()
        await answer.wait()
        wire.note_response(429)
        raise RuntimeError("throttled")

    trial = asyncio.create_task(gateway.call(call, provider="p", credential="c"))
    await started.wait()
    trial.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await trial
    (pk,) = w._seen
    leases = fleet.key(f"llmw:{{{pk}}}:leases")
    assert await fleet.client().zcard(leases) == 1
    answer.set()
    await until(lambda: not gateway._orphan_trials)
    assert await fleet.client().zcard(leases) == 0
    assert w._seen[pk].limit == 2  # its 429 counted


# -- slow servers, people on the key, two lanes --


async def _rounds(w: LLMWindow, fleet: FleetRedis, clock: SimClock, prefix: str, latency: float, n: int, *, chat: bool = False) -> None:
    for i in range(n):
        assert int((await w._run(fleet, lua.ACQUIRE, PK, f"{prefix}{i}", 660_000, 100, "1", "0", "chat" if chat else ""))[0])
        clock.advance_s(latency)
        await w._settle(fleet, PK, f"{prefix}{i}", _ticket(), 100, latency)


async def _grown(w: LLMWindow, fleet: FleetRedis, clock: SimClock) -> None:
    for i in range(3):
        await _clean_round(w, fleet, clock, f"grow{i}")
    assert await _limit(w, fleet) == 7


async def test_answers_that_slow_down_twice_send_it_back_to_the_start(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, cap=7)
    await _grown(w, fleet, sim_clock)
    await _rounds(w, fleet, sim_clock, "same", 5.5, 48)
    assert await _limit(w, fleet) == 7
    await fleet.client().hset(fleet.key(f"llmw:{{{PK}}}:state"), mapping={"rn": 0, "rs": 0})  # a round starts here
    await _rounds(w, fleet, sim_clock, "slow", 10.0, 24)
    assert await _limit(w, fleet) == 7  # one slow round can be chance
    await _rounds(w, fleet, sim_clock, "slower", 10.0, 24)
    assert await _limit(w, fleet) == 4


async def test_slow_answers_mean_nothing_when_the_provider_states_its_limits(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, cap=7)
    await _grown(w, fleet, sim_clock)
    hints = RateHints(60_000, None, 0.9, 30)
    for i in range(60):
        assert (await _ask(w, fleet, f"s{i}"))[0]
        sim_clock.advance_s(12)
        await w._settle(fleet, PK, f"s{i}", _ticket(hints=hints), 100, 12.0)
    assert await _limit(w, fleet) == 7


async def test_people_on_the_key_keep_an_unstated_window_at_its_start(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, cap=7)
    await _grown(w, fleet, sim_clock)

    async def limit(token: str, chat: str) -> int:
        return int((await w._run(fleet, lua.ACQUIRE, PK, token, 1, 100, "0", "0", chat))[2])

    assert await limit("a", "chat") == 4
    assert await limit("b", "") == 7


async def test_people_on_the_key_leave_a_stated_window_alone(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, cap=7)
    await _grown(w, fleet, sim_clock)
    assert (await _ask(w, fleet, "s"))[0]
    sim_clock.advance_s(5)
    await w._settle(fleet, PK, "s", _ticket(hints=RateHints(60_000, None, 0.9, 30)), 100, 5.0)
    assert int((await w._run(fleet, lua.ACQUIRE, PK, "c", 1, 100, "0", "0", "chat"))[2]) == 7


async def test_later_work_lets_the_first_lane_go_first_but_not_for_ever(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, start=1, cap=1)

    async def ask(token: str, later: str) -> bool:
        return bool(int((await w._run(fleet, lua.ACQUIRE, PK, token, 660_000, 100, "0", later, ""))[0]))

    async def done(token: str) -> None:
        await w._settle(fleet, PK, token, _ticket(), 100, 1.0)

    assert await ask("classify1", "1")
    assert not await ask("index1", "0")
    await done("classify1")
    assert not await ask("classify2", "1")
    assert await ask("index1", "0")
    await done("index1")
    assert await ask("classify2", "1")  # nobody waits in the first lane
    sim_clock.advance_s(11)
    assert not await ask("index2", "0")
    await done("classify2")
    assert await ask("classify3", "1")  # its last turn was over ten seconds ago


async def test_stage_jobs_and_classification_are_the_later_lane(fleet: FleetRedis, monkeypatch: pytest.MonkeyPatch) -> None:
    w = _window(fleet)
    seen: list[bool] = []
    slot = w.slot

    def spy(*args: object, later: bool = False, **kw: object) -> object:
        seen.append(later)
        return slot(*args, later=later, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(w, "slot", spy)
    gateway = LLMGateway(4, window=w)

    async def send() -> str:
        return "ok"

    await gateway.call(send, provider="p", credential="c")
    await gateway.call(send, provider="p", credential="c", call_site="classify")
    with llm_job("job"):
        await gateway.call(send, provider="p", credential="c")
    assert seen == [False, True, True]


# -- simulated providers: a sliding one-minute limit, an endless backlog, a clock the test moves --


class Provider:
    def __init__(self, rpm: int, tpm: int = 10**9, *, headers: bool, chat_rpm: int = 0) -> None:
        self.rpm, self.tpm, self.headers, self.chat_rpm = rpm, tpm, headers, chat_rpm
        self.sent: deque[tuple[float, int]] = deque()
        self.refusals: list[float] = []
        self.served = 0
        self._chat_at = 0.0

    def _used(self, now: float) -> tuple[int, int]:
        while self.chat_rpm and self._chat_at <= now:
            self.sent.append((self._chat_at, 500))
            self._chat_at += 60 / self.chat_rpm
        while self.sent and self.sent[0][0] <= now - 60:
            self.sent.popleft()
        return len(self.sent), sum(t for _, t in self.sent)

    def call(self, now: float, tokens: int) -> Ticket:
        requests, used = self._used(now)
        ok = requests < self.rpm and used + tokens <= self.tpm
        if ok:
            self.sent.append((now, tokens))
            self.served += 1
        else:
            self.refusals.append(now)
        hints = None
        if self.headers:
            left = min(1 - (requests + ok) / self.rpm, 1 - (used + tokens * ok) / self.tpm)
            hints = RateHints(self.rpm, self.tpm if self.tpm < 10**9 else None, max(0.0, left), 60)
        return _ticket(200 if ok else 429, hints)


async def _simulate(
    fleet: FleetRedis, clock: SimClock, provider: Provider, *, minutes: float, tokens: int = 1000, latency: float = 5.0, at=None,
) -> LLMWindow:
    w = _window(fleet)
    begin = clock.now_ms
    events: list[tuple[float, int, str, Ticket | None]] = [(0.0, 0, "", None)]
    n = 0
    while events:
        t, _, token, ticket = heapq.heappop(events)
        if t > minutes * 60:
            break
        clock.now_ms = begin + int(t * 1000)
        if at is not None and t >= at[0]:
            at[1](provider)
            at = None
        if ticket is not None:
            await w._settle(fleet, PK, token, ticket, tokens, latency if ticket.seen.status == 200 else 0.2)  # type: ignore[union-attr]
            continue
        n += 1
        granted, wait, _, _ = await _ask(w, fleet, f"t{n}", tokens)
        if granted:
            answer = provider.call(t, tokens)
            done = t + (latency if answer.seen.status == 200 else 0.2)  # type: ignore[union-attr]
            heapq.heappush(events, (done, n, f"t{n}", answer))
            heapq.heappush(events, (t + 0.01, n, "", None))
        else:
            heapq.heappush(events, (t + max(0.02, min(2.0, wait / 1000)), n, "", None))
    return w


@pytest.mark.parametrize(("rpm", "least_a_minute"), [(20, 7), (100, 35), (600, 110), (3000, 110)])
async def test_stated_limits_are_never_hit(fleet: FleetRedis, sim_clock: SimClock, rpm: int, least_a_minute: int) -> None:
    provider = Provider(rpm, headers=True)
    await _simulate(fleet, sim_clock, provider, minutes=10)
    assert provider.refusals == []
    assert least_a_minute <= provider.served / 10 <= rpm * RATE_ROOM


RATE_ROOM = 0.6  # half the limit, and the calls sent before the first answer stated it


async def test_a_stated_token_limit_is_never_hit(fleet: FleetRedis, sim_clock: SimClock) -> None:
    provider = Provider(3000, tpm=60_000, headers=True)
    await _simulate(fleet, sim_clock, provider, minutes=10, tokens=2000)
    assert provider.refusals == []
    assert 8 <= provider.served / 10 <= 18


async def test_chat_on_the_same_key_is_left_its_room(fleet: FleetRedis, sim_clock: SimClock) -> None:
    provider = Provider(100, headers=True, chat_rpm=45)
    await _simulate(fleet, sim_clock, provider, minutes=10)
    assert provider.refusals == []


async def test_a_stated_limit_that_drops_midway_is_followed(fleet: FleetRedis, sim_clock: SimClock) -> None:
    provider = Provider(600, headers=True)
    await _simulate(fleet, sim_clock, provider, minutes=12, at=(300, lambda p: setattr(p, "rpm", 60)))
    assert all(t < 330 for t in provider.refusals) and len(provider.refusals) <= 16


async def test_an_unstated_high_limit_is_grown_into(fleet: FleetRedis, sim_clock: SimClock) -> None:
    provider = Provider(3000, headers=False)
    w = await _simulate(fleet, sim_clock, provider, minutes=16)
    assert provider.refusals == [] and w._seen[PK].limit == 16


async def test_an_unstated_low_limit_is_learned_without_repeated_bursts(fleet: FleetRedis, sim_clock: SimClock) -> None:
    provider = Provider(20, headers=False)
    await _simulate(fleet, sim_clock, provider, minutes=60)
    late = [t for t in provider.refusals if t > 600]
    per_minute = [sum(1 for t in late if m * 60 <= t < (m + 1) * 60) for m in range(10, 60)]
    print("refusals", len(provider.refusals), "late", len(late), "worst minute", max(per_minute), "served/min", provider.served / 60)
    assert max(per_minute) <= 2 and len(late) <= 30
    assert provider.served / 60 >= 6


async def test_a_process_that_falls_behind_does_not_grow_the_window(fleet: FleetRedis, sim_clock: SimClock) -> None:
    late = 0.0
    w = _window(fleet, late_share=lambda: late)
    await _grown(w, fleet, sim_clock)
    late = mod.LATE_HOLD_SHARE
    for i in range(4):
        await _clean_round(w, fleet, sim_clock, f"late{i}")
    assert await _limit(w, fleet) == 7
    late = 0.0
    await _clean_round(w, fleet, sim_clock, "held")  # two minutes after the last late answer, not at once
    assert await _limit(w, fleet) == 7
    await _clean_round(w, fleet, sim_clock, "again")
    assert await _limit(w, fleet) == 8


async def test_a_process_far_behind_gives_up_one_call_a_minute_down_to_the_start(
    fleet: FleetRedis, sim_clock: SimClock, caplog: pytest.LogCaptureFixture
) -> None:
    late = 0.0
    w = _window(fleet, late_share=lambda: late)
    await _grown(w, fleet, sim_clock)
    late = mod.LATE_SHRINK_SHARE
    sizes = []
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=mod.logger.name):
        for i in range(5):
            await _clean_round(w, fleet, sim_clock, f"far{i}")
            sizes.append(await _limit(w, fleet))
    assert sizes == [6, 5, 4, 4, 4]
    for size in (6, 5, 4):
        logged_line(caplog.records, logging.INFO, "llm_window.changed", "change=behind", f"window={size}")
    assert sum(r.message == "llm_window.changed" for r in caplog.records) == 3


async def test_a_slow_round_before_a_late_process_gave_up_calls_does_not_stop_growth_for_good(fleet: FleetRedis, sim_clock: SimClock) -> None:
    late = 0.0
    w = _window(fleet, cap=7, late_share=lambda: late)
    await _grown(w, fleet, sim_clock)
    await fleet.client().hset(fleet.key(f"llmw:{{{PK}}}:state"), mapping={"rn": 0, "rs": 0})  # a round starts here
    await _rounds(w, fleet, sim_clock, "slow", 10.0, 24)
    late = mod.LATE_SHRINK_SHARE
    for i in range(3):
        await _clean_round(w, fleet, sim_clock, f"far{i}")
    assert await _limit(w, fleet) == 4
    late = 0.0
    for i in range(3):
        await _clean_round(w, fleet, sim_clock, f"fine{i}")
    assert await _limit(w, fleet) > 4


async def test_a_late_process_does_not_raise_what_stated_limits_allow(fleet: FleetRedis, sim_clock: SimClock) -> None:
    late = 0.0
    w = _window(fleet, start=2, late_share=lambda: late)
    # Half of 120 a minute at 5 s a call needs 6 at once.
    await fleet.client().hset(
        fleet.key(f"llmw:{{{PK}}}:state"),
        mapping={"limit": 16, "grew_at": sim_clock.now_ms, "rreq": 0.001, "rreq_at": sim_clock.now_ms, "lat": 5000},
    )
    assert await _limit(w, fleet) == 6
    late = mod.LATE_SHRINK_SHARE
    sizes = []
    for i in range(6):
        assert (await _ask(w, fleet, f"late{i}"))[0]
        sim_clock.advance_s(61)
        await w._settle(fleet, PK, f"late{i}", _ticket(), 100, 29.0)
        sizes.append(await _limit(w, fleet))
    assert sizes == [5, 4, 3, 2, 2, 2]


async def test_another_process_does_not_grow_what_a_late_one_gives_up(fleet: FleetRedis, sim_clock: SimClock) -> None:
    late, fine = _window(fleet, late_share=lambda: 0.9), _window(fleet, late_share=lambda: 0.0)
    await _grown(fine, fleet, sim_clock)
    for i in range(3):
        await _clean_round(late, fleet, sim_clock, f"late{i}")
        await _clean_round(fine, fleet, sim_clock, f"fine{i}")
    assert await _limit(fine, fleet) == 4


async def test_a_refusal_still_halves_the_window_of_a_late_process(fleet: FleetRedis, sim_clock: SimClock) -> None:
    w = _window(fleet, start=8, late_share=lambda: 0.9)
    assert (await _ask(w, fleet, "a"))[0]
    sim_clock.advance_s(5)
    await w._settle(fleet, PK, "a", _ticket(429), 100, 1.0)
    assert await _limit(w, fleet) == 4


async def test_a_late_process_does_not_take_its_own_delay_for_a_slow_server(fleet: FleetRedis, sim_clock: SimClock) -> None:
    late = 0.0
    w = _window(fleet, cap=7, late_share=lambda: late)
    await _grown(w, fleet, sim_clock)
    late = mod.LATE_HOLD_SHARE
    await _rounds(w, fleet, sim_clock, "slow", 30.0, 72)
    assert await _limit(w, fleet) == 7
