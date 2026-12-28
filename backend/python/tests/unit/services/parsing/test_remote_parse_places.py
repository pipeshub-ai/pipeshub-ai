"""The parsing service's 429s size the remote parse places and nothing else.

A 429 from the parsing service says it is at capacity, and its capacity can change. It must not narrow the index pools
(the service would see less of the load) nor pause every read; a throttle from a model provider still does both.
"""
from __future__ import annotations

import asyncio
import math
import statistics

import pytest

from app.services.messaging.backpressure import get_default_backpressure_coordinator
from app.services.parsing.client import ParsingClient
from app.services.parsing.remote_concurrency import (
    GROW_INTERVAL_SECONDS,
    THROTTLE_COOLDOWN_SECONDS,
    RemoteParseSlots,
    note_parsing_service_throttle,
    remote_parse_places,
    remote_parse_slots,
    reset_remote_parse_slots,
)
from tests.support.eventually import until
from tests.support.scripted_http import Script, install, response
from tests.unit.services.resource_governor.test_record_concurrency_wiring import (  # noqa: F401
    HEAVY,
    _throttled,
    _warm,
    rig_factory,
)

from .test_parsing_client import _no_sleep, _SecretsConfigService, _success_response

SIZE = 150


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _remote(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("USE_PARSING_SERVICE", "true")
    monkeypatch.setenv("PARSING_SERVICE_CONCURRENCY", str(SIZE))
    reset_remote_parse_slots()
    yield
    reset_remote_parse_slots()


def _client() -> ParsingClient:
    return ParsingClient(service_url="http://fake-parsing:8092", max_retries=2, retry_delay=0.0,
                         config_service=_SecretsConfigService())


async def _parse_through_429s(client: ParsingClient, throttles: int) -> None:
    script = Script(
        *[response(429, {"Retry-After": "1"}, {}) for _ in range(throttles)], response(200, body=_success_response())
    )
    with install(client, script), _no_sleep():
        await client.parse(file_content=b"d", record_name="a.csv", mime_type="text/csv", extension="csv")


# -- the index pools -----------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parsing_service_429s_do_not_cut_the_index_pool_but_size_the_places(rig_factory) -> None:  # noqa: F811
    rig = rig_factory()
    await _warm(rig)
    await rig.backlog(HEAVY)
    start = rig.limit(HEAVY)
    await _parse_through_429s(_client(), 3)
    assert rig.feedback.drain().throttles == {}, "the governor is told of no throttle"
    assert not get_default_backpressure_coordinator().is_paused(), "reads are not paused for it"
    for _ in range(4):
        await rig.tick()
    assert rig.limit(HEAVY) >= start
    assert remote_parse_places() < SIZE


@pytest.mark.asyncio
async def test_a_provider_throttle_still_cuts_the_index_pool(rig_factory) -> None:  # noqa: F811
    rig = rig_factory()
    await _warm(rig)
    await rig.backlog(HEAVY)
    start = rig.limit(HEAVY)
    await _throttled(rig, "llm_gateway")
    await rig.tick()
    assert rig.limit(HEAVY) == start * 3 // 4
    assert remote_parse_places() == SIZE, "a provider's throttle says nothing about the parsing service"


@pytest.mark.asyncio
async def test_without_remote_places_a_parsing_service_429_keeps_its_old_effect(
    monkeypatch: pytest.MonkeyPatch, rig_factory,  # noqa: F811
) -> None:
    monkeypatch.delenv("PARSING_SERVICE_CONCURRENCY")
    rig = rig_factory()
    await _warm(rig)
    await _parse_through_429s(_client(), 1)
    assert rig.feedback.drain().throttles == {"ParsingService": 1}
    assert get_default_backpressure_coordinator().is_paused()


# -- the places ----------------------------------------------------------------------------------------------------------------


def test_the_places_shrink_on_a_429_once_per_event_and_grow_back_when_it_stops() -> None:
    clock = _Clock()
    slots = RemoteParseSlots(SIZE, clock=clock)
    slots.on_throttled()
    assert slots.limit == SIZE * 3 // 4
    for _ in range(10):  # the calls in flight keep getting 429s for the same event
        clock.now += 0.1
        slots.on_throttled()
    assert slots.limit == SIZE * 3 // 4, "one cut per event"
    clock.now += THROTTLE_COOLDOWN_SECONDS
    slots.on_throttled()
    cut_twice = slots.limit
    assert cut_twice < SIZE * 3 // 4
    clock.now += GROW_INTERVAL_SECONDS - 0.1
    assert slots.limit == cut_twice, "no growth while a 429 is recent"
    for _ in range(40):
        clock.now += GROW_INTERVAL_SECONDS
        slots.limit  # noqa: B018
    assert slots.limit == SIZE


def test_the_places_catch_up_after_an_idle_spell() -> None:
    """Regrowth counts the quiet time that passed with no caller to read the limit, still capped at the configured width."""
    clock = _Clock()
    slots = RemoteParseSlots(SIZE, clock=clock)
    for _ in range(80):
        clock.now += THROTTLE_COOLDOWN_SECONDS - 1.0
        slots.on_throttled()
    assert slots.limit == 1
    clock.now += 3600.0
    assert slots.limit == SIZE
    slots.on_throttled()
    clock.now += 2 * GROW_INTERVAL_SECONDS + 1.0  # two whole intervals after the cut
    cut = math.floor(SIZE * 0.75)
    after_two = min(SIZE, cut + math.ceil(cut * 0.25))
    assert slots.limit == min(SIZE, after_two + math.ceil(after_two * 0.25))


def test_a_429_after_an_idle_spell_cuts_from_the_regrown_width() -> None:
    clock = _Clock()
    slots = RemoteParseSlots(SIZE, clock=clock)
    for _ in range(80):
        clock.now += THROTTLE_COOLDOWN_SECONDS - 1.0
        slots.on_throttled()
    clock.now += 3600.0  # nobody reads the limit while it is quiet
    slots.on_throttled()
    assert slots.limit == math.floor(SIZE * 0.75)


def test_reading_the_limit_does_not_change_what_the_places_do() -> None:
    """Growth is read off the clock, so a caller that looks at ``limit`` and one that does not must see the same places, including
    when the 429s and the reads fall exactly on a whole interval."""
    gaps = [0.0, 5.0, 5.0, 12.5, 5.0, 4.9, 0.1, 10.0, 5.0, 30.0]
    outcomes = []
    for reader in (False, True):
        clock = _Clock()
        slots = RemoteParseSlots(SIZE, clock=clock)
        seen = []
        for gap in gaps:
            clock.now += gap
            if reader:
                slots.limit  # noqa: B018
            slots.on_throttled()
            seen.append(slots._limit)
        outcomes.append(seen)
    assert outcomes[0] == outcomes[1]


def test_the_places_never_go_below_one() -> None:
    clock = _Clock()
    slots = RemoteParseSlots(SIZE, clock=clock)
    for _ in range(100):  # 429s without a whole quiet interval between them
        clock.now += THROTTLE_COOLDOWN_SECONDS - 1.0
        slots.on_throttled()
    assert slots.limit == 1


@pytest.mark.asyncio
async def test_a_waiter_is_admitted_when_the_places_grow_with_no_release() -> None:
    clock = _Clock()
    slots = RemoteParseSlots(4, clock=clock)
    for _ in range(4):
        assert await slots.acquire(0)
    slots.on_throttled()  # 4 -> 3, all four still in flight
    for _ in range(4):
        slots.release()
    for _ in range(3):
        assert await slots.acquire(0)
    waiter = asyncio.create_task(slots.acquire(30.0))
    assert await until(lambda: bool(slots._waiters)), "the caller joined the queue"
    assert not waiter.done()
    clock.now += GROW_INTERVAL_SECONDS
    assert await asyncio.wait_for(waiter, 5.0)


@pytest.mark.asyncio
async def test_places_follow_a_service_whose_capacity_rises_by_six_places_a_minute() -> None:
    """150 callers always waiting, calls last a minute, the service starts with two places and gains six a minute; a call
    beyond its places is answered 429. The places in use stay near what it can serve, and none sit idle."""
    clock = _Clock()
    slots = RemoteParseSlots(SIZE, clock=clock)
    ends: list[float] = []
    served: list[float] = []
    in_use: list[float] = []
    for second in range(900):
        clock.now = float(second)
        capacity = 2 + 0.1 * second
        while ends and min(ends) <= clock.now:
            ends.remove(min(ends))
            slots.release()
        while await slots.acquire(0.0):
            ends.append(clock.now + 60.0)
        if slots.in_use > capacity:
            slots.on_throttled()
        if second >= 120:
            served.append(min(slots.in_use, capacity) / capacity)
            in_use.append(slots.in_use / capacity)
    assert statistics.mean(served) >= 0.8, "the service's places are used"
    assert statistics.quantiles(in_use, n=20)[18] <= 1.2, "and not driven far past them"


def test_the_throttle_note_is_a_no_op_when_parsing_is_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("USE_PARSING_SERVICE")
    note_parsing_service_throttle()
    assert remote_parse_places() is None
    monkeypatch.setenv("USE_PARSING_SERVICE", "true")
    assert remote_parse_slots(SIZE).limit == SIZE


@pytest.mark.asyncio
async def test_a_waiter_out_of_time_is_not_granted_the_place_that_growth_frees_at_that_moment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The waiter's deadline and the next growth step fall on the same turn: the caller must get a refusal, not a place nobody releases."""
    loop = asyncio.get_running_loop()
    real_time, jump = loop.time, [0.0]
    monkeypatch.setattr(loop, "time", lambda: real_time() + jump[0])
    clock = _Clock()
    slots = RemoteParseSlots(4, clock=clock)
    slots.on_throttled()  # 4 -> 3
    for _ in range(3):
        assert await slots.acquire(0)
    waiter = asyncio.create_task(slots.acquire(10.0))
    await asyncio.sleep(0)
    assert not waiter.done()
    clock.now += GROW_INTERVAL_SECONDS  # growth to 4 is now due...
    jump[0] += 11.0  # ...and so is the waiter's deadline
    assert await asyncio.wait_for(waiter, 5.0) is False
    assert slots.in_use == 3 and not slots._waiters


@pytest.mark.asyncio
async def test_a_waiter_out_of_time_is_not_granted_by_another_waiters_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """The head waiter's deadline has passed and a later waiter's dispatch (or a release) reaches it first: it is refused, and the place
    goes to the next waiter that still has time."""
    loop = asyncio.get_running_loop()
    real_time, jump = loop.time, [0.0]
    monkeypatch.setattr(loop, "time", lambda: real_time() + jump[0])
    slots = RemoteParseSlots(1, clock=_Clock())
    assert await slots.acquire(0)
    early = asyncio.create_task(slots.acquire(5.0))
    late = asyncio.create_task(slots.acquire(60.0))
    await asyncio.sleep(0)
    jump[0] += 6.0  # early is out of time; late is not
    slots.release()  # the place is free: the head of the queue is early, which must not get it
    assert await asyncio.wait_for(late, 5.0) is True
    assert early.cancelled() is False and await early is False
    assert slots.in_use == 1 and not slots._waiters
