"""Places of a custom source push: the shared cases, giving back, and fairness under load."""

from __future__ import annotations

import asyncio
import heapq
import json
import random
import re
from dataclasses import replace
from pathlib import Path

import pytest

from app.connectors.sources.custom_source.contract import LIMITS
from app.connectors.sources.custom_source.places import (
    Caps,
    PlaceRule,
    Places,
    PlacesBusy,
)

SHARED = json.loads(
    (Path(__file__).parents[7] / "contracts" / "custom-source" / "places-cases.json").read_text(encoding="utf-8")
)


def _caps(shared: dict) -> dict:
    """The cases name the limits as Node does."""
    return {re.sub(r"[A-Z]", lambda c: f"_{c[0].lower()}", name): value for name, value in shared.items()}


def test_the_cases_use_the_limits_of_this_install() -> None:
    assert Caps(**_caps(SHARED["caps"])) == Caps()
    assert Caps().process == LIMITS["requestsInFlightPerProcess"]


@pytest.mark.parametrize("case", SHARED["cases"], ids=lambda case: case["name"])
def test_shared_case(case: dict) -> None:
    rule = PlaceRule(replace(Caps(**_caps(SHARED["caps"])), **_caps(case.get("caps", {}))))
    tickets = {}
    names = {}
    for step in case["steps"]:
        if "take" in step:
            times = step.get("times")
            for name in [step["take"]] if times is None else [f"{step['take']}#{i + 1}" for i in range(times)]:
                ticket = rule.request(step["org"], step["source"], step.get("kind", "normal"))
                tickets[name], names[ticket] = ticket, name
                assert rule.holds(ticket) is step["held"], name
                if not step["held"]:
                    assert rule.waits(ticket) is not step.get("refused", False), name
        elif "release" in step:
            assert [names[t] for t in rule.release(tickets[step["release"]])] == step["granted"], step
        else:
            assert rule.retry_after_seconds(step["org"]) == step["retryAfter"]


async def _hold(places: Places, entered: asyncio.Event, leave: asyncio.Event, **who: object) -> None:
    async with places.take("o1", "s1", **who):
        entered.set()
        await leave.wait()


def _one_place(wait: float = 5.0) -> Places:
    return Places(Caps(process=1, urgent=0), wait_seconds=wait)


async def _is_free(places: Places) -> bool:
    try:
        async with asyncio.timeout(1):
            async with places.take("other", "other"):
                return True
    except PlacesBusy:
        return False


async def test_a_waiting_request_gets_the_place_when_it_is_given_back() -> None:
    places, entered, leave = _one_place(), asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(_hold(places, entered, leave))
    await entered.wait()
    second = asyncio.Event()
    waiter = asyncio.create_task(_hold(places, second, leave))
    await asyncio.sleep(0)
    assert not second.is_set()
    leave.set()
    await asyncio.gather(holder, waiter)
    assert second.is_set()


async def test_no_place_within_the_wait_is_busy_with_a_retry_after() -> None:
    places = _one_place(wait=0.01)
    async with places.take("o1", "s1"):
        with pytest.raises(PlacesBusy) as refused:
            async with places.take("o2", "s2"):
                pytest.fail("the second place does not exist")
        assert refused.value.retry_after_seconds == 1
    assert await _is_free(places)


async def test_too_many_waiting_of_one_org_is_busy_at_once() -> None:
    places = Places(Caps(process=1, urgent=0, waiting=0, urgent_waiting=0), wait_seconds=30)
    async with places.take("o1", "s1"):
        async with asyncio.timeout(1):
            with pytest.raises(PlacesBusy) as refused:
                async with places.take("o2", "s2"):
                    pytest.fail("the second place does not exist")
        assert refused.value.retry_after_seconds == 1
    assert await _is_free(places)


@pytest.mark.parametrize("how", ["error", "cancel"])
async def test_the_place_is_given_back_when_the_work_fails_or_is_cancelled(how: str) -> None:
    places, entered = _one_place(), asyncio.Event()

    async def work() -> None:
        async with places.take("o1", "s1"):
            entered.set()
            if how == "error":
                raise RuntimeError("boom")
            await asyncio.Event().wait()

    task = asyncio.create_task(work())
    await entered.wait()
    task.cancel()
    with pytest.raises((RuntimeError, asyncio.CancelledError)):
        await task
    assert await _is_free(places)


@pytest.mark.parametrize("granted_first", [False, True])
async def test_a_request_cancelled_while_waiting_keeps_nothing(granted_first: bool) -> None:
    places, entered, leave = _one_place(), asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(_hold(places, entered, leave))
    await entered.wait()
    waiter = asyncio.create_task(_hold(places, asyncio.Event(), asyncio.Event()))
    await asyncio.sleep(0)
    if granted_first:
        # The place is handed over and the waiter is cancelled before it has run.
        leave.set()
        await holder
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    leave.set()
    await holder
    assert await _is_free(places)


# A simulation in virtual seconds: 50 sources, each with 4 requests always in flight, against 16 places.

SOURCES = 50
WORK_SECONDS = 4.0
WAIT_SECONDS = 5.0
# Some three rounds of the control's worst gap. The clock is simulated; the cost is in the number of turns.
RUN_SECONDS = 600.0


class _ArrivalOrder(PlaceRule):
    """The control: whoever asked first, with no memory of who was served."""

    def _turn_of(self, ticket) -> tuple[int, ...]:
        return (ticket.arrived,)


def _simulate(rule: PlaceRule) -> tuple[list[float], list[float], list[int]]:
    """Seconds each busy source went without a saved request at the worst, how long each small push took, and how
    many requests each busy source got saved."""
    rng = random.Random(7)
    events: list[tuple[float, int, str, object]] = []
    order = 0

    def at(when: float, what: str, data: object) -> None:
        nonlocal order
        order += 1
        heapq.heappush(events, (when, order, what, data))

    waiting: dict = {}
    last_saved = [0.0] * SOURCES
    worst_gap = [0.0] * SOURCES
    small: list[float] = []
    saved = [0] * SOURCES
    now = 0.0

    def started(tickets: list) -> None:
        for ticket in tickets:
            if ticket in waiting:
                at(now + WORK_SECONDS * rng.uniform(0.75, 1.25), "done", (ticket, waiting.pop(ticket)))

    def ask(lane: tuple[int, float]) -> None:
        source, _first_asked = lane
        ticket = rule.request(f"org{source}", f"source{source}")
        waiting[ticket] = lane
        if rule.holds(ticket):
            started([ticket])
        else:
            at(now + WAIT_SECONDS, "timeout", ticket)

    for source in range(SOURCES):
        for _ in range(4):
            at(rng.uniform(0, 5), "ask", (source, 0.0))
    # Source number SOURCES is the small one: a single push once a minute.
    for minute in range(1, int(RUN_SECONDS // 60)):
        at(minute * 60.0, "ask", (SOURCES, minute * 60.0))

    while events and events[0][0] < RUN_SECONDS:
        now, _, what, data = heapq.heappop(events)
        if what == "ask":
            ask(data)
        elif what == "timeout" and data in waiting:
            retry = rule.retry_after_seconds(data.org)
            lane = waiting.pop(data)
            started(rule.release(data))
            at(now + retry + rng.uniform(0, 1), "ask", lane)
        elif what == "done":
            ticket, (source, first_asked) = data
            started(rule.release(ticket))
            if source == SOURCES:
                small.append(now - first_asked)
                continue
            worst_gap[source] = max(worst_gap[source], now - last_saved[source])
            last_saved[source] = now
            saved[source] += 1
            at(now, "ask", (source, now))
    return [max(gap, now - last) for gap, last in zip(worst_gap, last_saved)], small, saved


def test_under_fifty_busy_sources_every_source_keeps_moving_and_a_small_push_gets_through() -> None:
    gaps, small, saved = _simulate(PlaceRule(Caps()))
    control_gaps, control_small, _ = _simulate(_ArrivalOrder(Caps()))
    print(f"fair: worst gap {max(gaps):.0f}s, small push {max(small):.0f}s over {len(small)}")
    print(f"arrival order: worst gap {max(control_gaps):.0f}s, small push {max(control_small):.0f}s over {len(control_small)}")
    assert len(small) == RUN_SECONDS // 60 - 1
    assert max(small) < 30
    assert max(gaps) < 90
    assert max(control_gaps) > 2 * max(gaps)
    # Each source gets many turns, and none much more than another.
    print(f"saved for each busy source: {min(saved)} to {max(saved)}")
    assert min(saved) >= 30
    assert max(saved) <= 1.25 * min(saved)
