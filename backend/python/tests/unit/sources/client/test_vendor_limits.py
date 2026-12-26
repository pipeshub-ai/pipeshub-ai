"""``app.sources.client.vendor_limits``: calls stay within a vendor's limits, and find out what those are.

Hours of traffic on virtual time against ``Vendor``, which counts as real ones do and says no more than they say.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import math
import re
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import TYPE_CHECKING

import httpx
import pytest

from app.connectors.core.sync.run_context import set_run_sync_id
from app.services.rate_budget import RedisRateBudget, set_shared_budget
from app.sources.client import vendor_limits
from app.sources.client.resilience import ResiliencePolicy
from app.sources.client.vendor_limits import (
    MAX_WAIT_S,
    Limit,
    VendorLimitReached,
    VendorLimits,
    acquire,
    also_wait_for,
    limit_request,
    limits_of,
    seconds_until,
    send_within_limits,
)
from harness_core.testing.virtual_time import on_virtual_time, run_on_virtual_time
from tests.support.fake_redis_connection_provider import FakeRedisConnectionProvider

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator, Mapping

MINUTE, HOUR, DAY = 60, 3600, 86_400
WORK_S = 0.3
HEADERS = ("X-RateLimit-Limit", "X-RateLimit-Remaining", "X-RateLimit-Reset")


class Vendor:
    """Serves ``at_once`` calls at a time, and ``per[seconds]`` points in a window that begins with its first call."""

    def __init__(
        self, at_once: float = math.inf, per: Mapping[int, int] | None = None, *, announces: bool = False,
        says: int = 0, says_why: bool = False, locks_out: float = 0, takes: float = 0, works: float = WORK_S,
    ) -> None:  # fmt: skip
        self.at_once, self.per, self.announces = at_once, dict(per or {}), announces
        self.says = says  # the Retry-After; the true one when it is 0
        self.says_why = says_why  # that too many calls are open
        self.locks_out = locks_out  # it serves nothing for so long after a refusal, which it does not say
        self.takes = takes  # so long to refuse
        self.works = works  # so long to serve
        self.open = self.most_open = self.served = 0
        self.refused_at: list[float] = []
        self.down_until = 0.0
        self._windows: dict[int, tuple[float, float]] = {}  # seconds: (points spent, when it begins anew)

    async def answer(self, points: float = 1) -> tuple[int, dict[str, str]]:
        await asyncio.sleep(0.02)
        now = asyncio.get_running_loop().time()
        for seconds in self.per:
            if now >= self._windows.get(seconds, (0, 0))[1]:
                self._windows[seconds] = (0, now + seconds)
        full = [ends - now for seconds, (spent, ends) in self._windows.items() if spent + points > self.per[seconds]]
        if full or self.open >= self.at_once or now < self.down_until:
            self.refused_at.append(now)
            self.down_until = max(self.down_until, now + self.locks_out if now >= self.down_until else 0)
            await asyncio.sleep(self.takes)
            return 429, {"Retry-After": str(self.says or math.ceil(max(full, default=2)))}
        for seconds, (spent, ends) in self._windows.items():
            self._windows[seconds] = (spent + points, ends)
        self.open += 1
        self.most_open = max(self.most_open, self.open)
        await asyncio.sleep(self.works)
        self.open -= 1
        self.served += 1
        if not self.announces:
            return 200, {}
        ((seconds, (spent, ends)),) = self._windows.items()
        left = max(0, self.per[seconds] - spent)
        return 200, dict(zip(HEADERS, (str(self.per[seconds]), str(left), str(ends - now)), strict=True))


async def read(vendor: Vendor, *spends: VendorLimits, points: float = 1, patience: float = math.inf) -> None:
    """One call, sent again until the vendor serves it. It gives up when it is told to come back in more than 20 s."""
    deadline = asyncio.get_running_loop().time() + patience
    while True:
        try:
            call = await acquire(dict.fromkeys(spends, points), deadline)
        except VendorLimitReached as reached:
            if reached.seconds > 20:
                raise
            await asyncio.sleep(reached.seconds)
            continue
        status, headers = await vendor.answer(points)
        if status == 200:
            call.served(headers)
            call.end()
            return
        call.refused(seconds_until(headers["Retry-After"]), at_once=vendor.says_why, headers=headers)


async def sync(
    vendor: Vendor, *spends: VendorLimits, calls: int, workers: int = 16, points: float = 1, patience: float = math.inf
) -> float:
    """Make ``calls`` calls as fast as they may go; how long that took."""
    loop, todo = asyncio.get_running_loop(), iter(range(calls))
    started = loop.time()

    async def worker() -> None:
        for _ in todo:
            await read(vendor, *spends, points=points, patience=patience)

    await asyncio.gather(*(worker() for _ in range(workers)))
    return loop.time() - started


def learned(limits: VendorLimits) -> dict[float, float]:
    """The numbers it knows; of one the vendor is being asked about, the last."""
    numbers = {n.seconds: n.value if n.value < math.inf else n._raised_from for n in limits._all}
    return {seconds: number for seconds, number in numbers.items() if number}


@pytest.mark.parametrize(
    ("serves", "declared", "calls", "refused"),
    [
        pytest.param({"at_once": 4}, [Limit()], 2_000, 8, id="at once, number not known"),
        pytest.param({"at_once": 4}, [Limit(guess=4)], 2_000, 2, id="at once, as published"),
        pytest.param({"at_once": 4}, [Limit(guess=10)], 2_000, 12, id="at once, less than published"),
        # In the rest the calls on their way when the limit is found, one of each worker, are refused as well.
        pytest.param({"per": {1: 5}}, [Limit(1)], 1_000, 16, id="per second"),
        pytest.param({"per": {MINUTE: 50}}, [Limit(MINUTE)], 600, 40, id="per minute"),
        pytest.param({"per": {HOUR: 500}}, [Limit(HOUR, 1_000)], 1_700, 40, id="per hour, half of what is published"),
        pytest.param({"per": {DAY: 500}}, [Limit(DAY)], 1_200, 40, id="per day"),
        pytest.param({"per": {MINUTE: 3_000}}, [Limit(MINUTE, 6_000)], 1_500, 56, id="in points"),
        pytest.param({"at_once": 4}, [], 2_000, 12, id="at once, not declared"),
        pytest.param({"per": {1: 5}}, [], 1_000, 16, id="per second, not declared"),
        pytest.param({"per": {MINUTE: 50}}, [], 600, 60, id="per minute, not declared"),
        pytest.param({"at_once": 8, "per": {1: 10, MINUTE: 300, HOUR: 2_000}}, [], 4_500, 100, id="four limits, none declared"),
        pytest.param(
            {"at_once": 8, "per": {1: 10, MINUTE: 300, HOUR: 2_000}},
            [Limit(guess=8), Limit(1, 10), Limit(MINUTE, 600), Limit(HOUR, 2_000)], 4_500, 36, id="four limits together",
        ),
        pytest.param(
            {"at_once": 2, "per": {1: 4, MINUTE: 200}}, [Limit(), Limit(1), Limit(MINUTE, 200)], 1_500, 30,
            id="three limits, one known",
        ),
    ],
)
def test_learns_what_the_vendor_serves(serves: dict, declared: list[Limit], calls: int, refused: int) -> None:
    async def main() -> None:
        vendor, limits = Vendor(**serves), VendorLimits("test", declared)
        points = 20 if vendor.per == {MINUTE: 3_000} else 1

        took = await sync(vendor, limits, calls=calls, points=points)

        best = max(calls * WORK_S / vendor.at_once, *(calls * points // n * s for s, n in vendor.per.items()), 0)
        assert vendor.served == calls
        assert len(vendor.refused_at) <= refused
        assert took <= 1.35 * best

    run_on_virtual_time(main)


@pytest.mark.parametrize(("serves", "guess", "calls"), [({"at_once": 6}, Limit(guess=2), 12_000), ({"per": {60: 900}}, Limit(60, 50), 15_000)])
def test_a_number_that_is_too_low_is_raised_until_the_vendor_refuses(serves: dict, guess: Limit, calls: int) -> None:
    async def main() -> None:
        vendor, limits = Vendor(**serves), VendorLimits("test", [guess])
        took = await sync(vendor, limits, calls=calls)
        assert learned(limits) == {guess.seconds: pytest.approx(900 if guess.seconds else 6, rel=0.05)}
        assert took < 25 * MINUTE, "each raise that holds doubles the next step"
        assert len(vendor.refused_at) <= 20

    run_on_virtual_time(main)


@pytest.mark.parametrize("says", [0, 10])
@on_virtual_time
async def test_a_limit_the_vendor_lowers_is_found_again(says: int) -> None:
    vendor, limits = Vendor(per={1: 6}, says=says), VendorLimits("test", [Limit(guess=12), Limit(1, 6)])
    await sync(vendor, limits, calls=300)
    vendor.per[1] = 1
    assert await sync(vendor, limits, calls=300) < 2 * 300
    assert learned(limits)[1] == 1


@pytest.mark.parametrize(
    ("ways", "calls", "refused"),
    [
        pytest.param({"says": 30}, 1_000, 12, id="always says 30 s"),
        pytest.param({"locks_out": 30}, 1_000, 60, id="locks out for 30 s, and says 1"),
        pytest.param({"takes": 3}, 1_000, 60, id="takes 3 s to refuse"),
    ],
)
@on_virtual_time
async def test_a_vendor_that_refuses_in_an_odd_way_is_understood_all_the_same(ways: dict, calls: int, refused: int) -> None:
    vendor, limits = Vendor(per={1: 5}, **ways), VendorLimits("test", [Limit(guess=20), Limit(1, 15), Limit(HOUR)])
    took = await sync(vendor, limits, calls=calls)
    assert learned(limits)[1] == pytest.approx(5, abs=1)
    assert len(vendor.refused_at) <= refused
    assert took <= 2.5 * calls / 5


@on_virtual_time
async def test_a_call_that_is_still_to_be_refused_was_not_served_with_the_others() -> None:
    vendor = Vendor(at_once=1, takes=10, works=0.1)
    limits = VendorLimits("test", [Limit(guess=1), Limit(MINUTE, 2_000)])
    await sync(vendor, limits, calls=4_000)
    assert learned(limits) == {0: 1, MINUTE: 2_000}
    assert len(vendor.refused_at) < 10


@pytest.mark.parametrize("says_why", [False, True])
@pytest.mark.parametrize(("serves", "then", "works", "calls"), [(6, 3, 30, 300), (10, 8, 5, 2_000)])
@on_virtual_time
async def test_a_limit_the_vendor_lowers_is_found_with_slow_calls_too(
    serves: int, then: int, works: float, calls: int, says_why: bool
) -> None:
    vendor, limits = Vendor(at_once=serves, works=works, says_why=says_why), VendorLimits("test", [Limit(guess=serves)])
    await sync(vendor, limits, calls=200)
    vendor.at_once, before = then, len(vendor.refused_at)
    assert await sync(vendor, limits, calls=calls) < 1.35 * calls * works / then
    assert len(vendor.refused_at) - before < 0.06 * calls


@pytest.mark.parametrize(("every", "within"), [(MINUTE, 1.2), (15, 1.45)])
@pytest.mark.parametrize("says_why", [False, True])
@pytest.mark.parametrize(
    ("serves", "declared", "workers"),
    [(4, [Limit(guess=4), Limit(10 * MINUTE, 10_000)], 1), (4, [Limit(guess=4)], 16), (math.inf, [], 8)],
)
@on_virtual_time
async def test_a_vendor_that_is_busy_for_a_moment_now_and_then_costs_those_moments_only(
    serves: float, declared: list[Limit], workers: int, says_why: bool, every: int, within: float
) -> None:
    async def busy() -> None:
        while True:
            await asyncio.sleep(every)
            vendor.down_until = asyncio.get_running_loop().time() + 0.5

    vendor, limits, others = Vendor(serves, says_why=says_why), VendorLimits("test", declared), asyncio.create_task(busy())
    at_once = min(serves, workers)
    assert await sync(vendor, limits, calls=5_000 * at_once, workers=workers) < within * 5_000 * WORK_S
    others.cancel()


@pytest.mark.parametrize("says_why", [False, True])
@on_virtual_time
async def test_two_processes_share_what_the_vendor_serves(says_why: bool) -> None:
    vendor = Vendor(at_once=4, says_why=says_why)
    processes = [VendorLimits("test", [Limit(guess=4)]) for _ in range(2)]
    took = await asyncio.gather(*(sync(vendor, limits, calls=5_000) for limits in processes))
    assert max(took) < 1.25 * 10_000 * WORK_S / 4
    assert len(vendor.refused_at) < 0.02 * 10_000


@on_virtual_time
async def test_a_limit_that_changed_once_is_soon_tried_again() -> None:
    vendor, limits = Vendor(at_once=4), VendorLimits("test", [Limit(guess=4)])
    await sync(vendor, limits, calls=6_000)
    assert len(vendor.refused_at) >= 3, "raises that were refused: the next one is not due for minutes"
    vendor.at_once = 2
    await sync(vendor, limits, calls=100)
    assert learned(limits)[0] < 4
    vendor.at_once = 9
    assert await sync(vendor, limits, calls=6_000) < 10 * MINUTE


@on_virtual_time
async def test_a_raise_that_is_refused_is_undone_and_tried_less_and_less_often() -> None:
    vendor, limits = Vendor(at_once=4), VendorLimits("test", [Limit(guess=4)])
    await sync(vendor, limits, calls=50_000)
    first, *tries = vendor.refused_at
    gaps = [after - before for before, after in zip([first, *tries], tries, strict=False)]
    assert len(tries) >= 3
    assert all(later > 1.8 * earlier for earlier, later in zip(gaps, gaps[1:], strict=False))
    assert learned(limits) == {0: 4}


@on_virtual_time
async def test_a_refused_raise_leaves_the_number_that_held() -> None:
    limits = VendorLimits("test", [Limit(guess=4)])
    await sync(Vendor(), limits, calls=900, workers=4)
    assert learned(limits) == {0: 5}, "four were served for a minute"
    *others, fifth = [await acquire({limits: 1}) for _ in range(5)]
    for call in others[:3]:  # their answers overtake the refusal
        call.served()
        call.end()
    fifth.refused()
    assert learned(limits) == {0: 4}


@pytest.mark.parametrize(
    ("says_why", "every", "lasts", "within"), [(False, 2 * MINUTE, 3, 1.25), (True, 2 * MINUTE, 3, 1.25), (True, 30, 6, 1.35)]
)
@on_virtual_time
async def test_a_vendor_that_serves_fewer_for_a_moment_is_soon_read_as_before(
    says_why: bool, every: int, lasts: int, within: float
) -> None:
    async def now_and_then() -> None:
        while True:
            await asyncio.sleep(every)
            vendor.at_once = 2
            await asyncio.sleep(lasts)
            vendor.at_once = 4

    vendor, limits = Vendor(at_once=4, says_why=says_why), VendorLimits("test", [Limit(guess=4)])
    others = asyncio.create_task(now_and_then())
    assert await sync(vendor, limits, calls=20_000) < within * 20_000 * WORK_S / 4
    others.cancel()


@on_virtual_time
async def test_a_number_that_fell_twice_is_soon_what_it_was_at_first() -> None:
    vendor, limits = Vendor(at_once=8, says_why=True, takes=1), VendorLimits("test", [Limit(guess=8)])
    await sync(vendor, limits, calls=40_000)
    assert len(vendor.refused_at) >= 4, "raises that were refused: the next one is not due for minutes"
    for vendor.at_once in (3, 1):
        await sync(vendor, limits, calls=12 * vendor.at_once)
    assert learned(limits) == {0: 1}
    vendor.at_once = 8
    await sync(vendor, limits, calls=100)
    assert learned(limits)[0] >= 8


@on_virtual_time
async def test_a_number_is_not_tried_again_sooner_than_a_refusal_costs() -> None:
    vendor, limits = Vendor(at_once=4, says=30), VendorLimits("test", [Limit(guess=4)])
    await sync(vendor, limits, calls=100)
    vendor.at_once = 2
    while learned(limits) == {0: 4}:
        await sync(vendor, limits, calls=10)
    found = len(vendor.refused_at)
    await sync(vendor, limits, calls=180)
    assert len(vendor.refused_at) == found


@on_virtual_time
async def test_after_long_pauses_a_number_is_tried_again_after_a_minute_all_the_same() -> None:
    vendor, limits = Vendor(at_once=4, says=10 * MINUTE, says_why=True), VendorLimits("test", [Limit(guess=4)])
    await sync(vendor, limits, calls=100)
    while learned(limits)[0] > 1:
        vendor.down_until = asyncio.get_running_loop().time() + 9
        await sync(vendor, limits, calls=3)
    assert await sync(vendor, limits, calls=6_000) < 1.6 * 6_000 * WORK_S / 4


@on_virtual_time
async def test_a_number_that_does_not_hold_any_more_is_tried_less_and_less_often() -> None:
    vendor, limits = Vendor(at_once=4), VendorLimits("test", [Limit(guess=4)])
    await sync(vendor, limits, calls=600)
    vendor.at_once = 2
    await sync(vendor, limits, calls=6_000)
    found = len(vendor.refused_at)
    assert await sync(vendor, limits, calls=4_000) > 10 * MINUTE
    assert len(vendor.refused_at) <= found + 2


@on_virtual_time
async def test_a_number_the_vendor_never_served_is_not_tried_again_soon() -> None:
    vendor, limits = Vendor(at_once=4), VendorLimits("test", [Limit(guess=12)])
    await sync(vendor, limits, calls=100)
    assert learned(limits) == {0: 4}
    found = len(vendor.refused_at)
    await sync(vendor, limits, calls=600)
    assert len(vendor.refused_at) == found


@on_virtual_time
async def test_one_more_that_was_served_for_a_moment_is_not_tried_again_soon() -> None:
    vendor, limits = Vendor(), VendorLimits("test", [Limit(guess=4)])
    await sync(vendor, limits, calls=900, workers=4)
    assert learned(limits) == {0: 5}, "four were served for a minute"
    await sync(vendor, limits, calls=50, workers=5)
    vendor.at_once = 4
    await sync(vendor, limits, calls=100)
    assert learned(limits) == {0: 4}
    found = len(vendor.refused_at)
    await sync(vendor, limits, calls=1_000)
    assert len(vendor.refused_at) == found, "four is what held"


@on_virtual_time
async def test_a_number_is_tried_again_once_a_day_at_least() -> None:
    vendor, limits = Vendor(per={HOUR: 5}, says=1), VendorLimits("test", [Limit(HOUR, 5)])
    await sync(vendor, limits, calls=10 * 24 * 5)
    assert sum(at > 7 * DAY for at in vendor.refused_at) >= 2


@on_virtual_time
async def test_a_raise_that_holds_is_soon_followed_by_the_next() -> None:
    vendor, limits = Vendor(at_once=4), VendorLimits("test", [Limit(guess=4)])
    await sync(vendor, limits, calls=6_000)
    assert len(vendor.refused_at) >= 3
    vendor.at_once = 9
    await sync(vendor, limits, calls=20_000)
    assert learned(limits) == {0: 9}, "though the last ones were refused"


@on_virtual_time
async def test_a_burst_of_refusals_halves_a_number_at_most() -> None:
    limits = VendorLimits("test", [Limit(guess=16)])
    calls = [await acquire({limits: 1}) for _ in range(16)]
    await asyncio.sleep(WORK_S)
    for call in calls:
        call.refused(at_once=True)
    assert learned(limits) == {0: 8}, "something else than the limit can be the cause"


@pytest.mark.parametrize(("workers", "calls"), [(4, 900), (1, 2_000)])
@on_virtual_time
async def test_finds_out_whose_limit_a_refusal_is_about(workers: int, calls: int) -> None:
    """A call spends its user's limits and the app's, and the vendor refuses it without saying for which."""
    vendor, app = Vendor(per={MINUTE: 400}), VendorLimits("app", [Limit(MINUTE)])
    users = [VendorLimits("user", [Limit(guess=8), Limit(MINUTE, 300)]) for _ in range(5)]
    took = await asyncio.gather(*(sync(vendor, user, app, calls=calls, workers=workers) for user in users))
    assert max(took) < 1.1 * 5 * calls / 400 * MINUTE
    assert len(vendor.refused_at) <= 0.02 * 5 * calls
    assert learned(app)[MINUTE] == pytest.approx(400, rel=0.1)
    assert [learned(user)[MINUTE] for user in users] == [300] * 5


@pytest.mark.parametrize(
    ("at_once", "per", "published", "workers"),
    [(10, {1: 18, MINUTE: 900}, 40, 16), (math.inf, {1: 18, MINUTE: 900}, 40, 16), (5, {1: 9, MINUTE: 297}, 20, 4)],
)
@on_virtual_time
async def test_a_crowded_second_is_not_taken_for_a_full_minute(
    at_once: float, per: dict[int, int], published: int, workers: int
) -> None:
    vendor, limits = Vendor(at_once, per), VendorLimits("test", [Limit(guess=10), Limit(1, published), Limit(MINUTE)])
    assert await sync(vendor, limits, calls=1_500, workers=workers) < 1.2 * 1_500 / per[MINUTE] * MINUTE


@pytest.mark.parametrize("refused", [slice(10), slice(6, 16)])
@on_virtual_time
async def test_a_burst_that_was_refused_in_part_does_not_count_as_served(refused: slice) -> None:
    limits = VendorLimits("test", [Limit(guess=16)])
    calls = [await acquire({limits: 1}) for _ in range(16)]
    for call in calls[refused]:
        call.refused()
    for call in calls:  # says nothing for those that were refused
        call.served()
    assert {number.proven for number in limits._all} == {6}


@on_virtual_time
async def test_calls_that_end_together_were_all_served_at_once() -> None:
    limits = VendorLimits("test", [Limit(guess=8)])
    calls = [await acquire({limits: 1}) for _ in range(4)]
    await asyncio.sleep(2)
    for call in calls:
        call.served()
        call.end()
    assert {number.proven for number in limits._all} == {4}, "also in the second in which they were sent"


@on_virtual_time
async def test_a_call_that_was_the_only_one_open_was_not_one_too_many() -> None:
    limits = VendorLimits("test", [Limit(guess=1), Limit(MINUTE, 100)])
    for _ in range(79):
        await read(Vendor(), limits)
    await asyncio.sleep(2)
    (await acquire({limits: 1})).refused()
    assert learned(limits) == {0: 1, MINUTE: 79}


@on_virtual_time
async def test_a_number_that_is_used_up_is_blamed_before_one_nobody_knows() -> None:
    limits = VendorLimits("test", [Limit(MINUTE, 20)])
    for _ in range(19):  # they stay open
        (await acquire({limits: 1})).served()
    (await acquire({limits: 1})).refused()
    assert learned(limits) == {MINUTE: 19}


@on_virtual_time
async def test_the_wait_shows_which_calls_the_vendor_counts() -> None:
    limits = VendorLimits("test", [Limit(MINUTE)])
    for _ in range(2):  # the first of a minute nobody knows a number of is doubted
        for calls in (30, 20):
            await asyncio.sleep(40)
            await sync(Vendor(), limits, calls=calls, workers=1)
        await asyncio.sleep(2)
        (await acquire({limits: 1})).refused(50)
    assert learned(limits)[MINUTE] == 20, "its minute began 10 s ago"


@on_virtual_time
async def test_refusals_of_one_window_are_about_the_same() -> None:
    limits = VendorLimits("test", [Limit(MINUTE, 100)])
    for _ in range(2):
        await sync(Vendor(), limits, calls=20, workers=1)
        await asyncio.sleep(2)
        (await acquire({limits: 1})).refused()
    assert learned(limits) == {MINUTE: 100}, "somebody else's calls can be why it is used up so early"


@pytest.mark.parametrize(("served", "number"), [(5, 50), (20, 100)])
@on_virtual_time
async def test_a_refusal_minutes_later_is_about_something_else_when_enough_was_served(served: int, number: int) -> None:
    limits = VendorLimits("test", [Limit(MINUTE, 100)])
    for calls in (20, served):
        await sync(Vendor(), limits, calls=calls, workers=1)
        await asyncio.sleep(2)
        (await acquire({limits: 1})).refused()
        await asyncio.sleep(200)
    assert learned(limits) == {MINUTE: number}


@on_virtual_time
async def test_refusals_with_nothing_served_between_them_count_as_one() -> None:
    limits = VendorLimits("test", [Limit(MINUTE, 100)])
    for pause in (55, 0):  # the second is too close to the first to be about something else
        await sync(Vendor(), limits, calls=20, workers=1)
        await asyncio.sleep(2)
        (await acquire({limits: 1})).refused()
        await asyncio.sleep(pause)
    assert learned(limits) == {MINUTE: 50}
    for _ in range(4):
        (await acquire({limits: 1})).refused()
    assert learned(limits) == {MINUTE: 50}


@on_virtual_time
async def test_a_refusal_shows_what_the_points_do_not_add_up_to() -> None:
    limits = VendorLimits("test", [Limit(MINUTE, 100)])
    for _ in range(3):
        await read(Vendor(), limits, points=20)
    await asyncio.sleep(2)
    (await acquire({limits: 20})).refused()
    assert learned(limits) == {MINUTE: 79}, "60 were served and 80 were too many"


@on_virtual_time
async def test_follows_what_the_vendors_headers_say() -> None:
    vendor, limits = Vendor(per={MINUTE: 100}, announces=True), VendorLimits("test", [Limit(MINUTE, headers=HEADERS)])
    await sync(vendor, limits, calls=250)
    assert learned(limits) == {MINUTE: 100}
    vendor.per[MINUTE] = 40
    await sync(vendor, limits, calls=250)
    assert learned(limits)[MINUTE] == 40
    assert len(vendor.refused_at) <= 16, "only the change is not announced, to the calls on their way"


@on_virtual_time
async def test_what_the_headers_say_is_not_doubted() -> None:
    vendor, limits = Vendor(per={HOUR: 100}, announces=True), VendorLimits("test", [Limit(HOUR, headers=HEADERS)])
    assert await sync(vendor, limits, calls=80) < MINUTE
    (await acquire({limits: 1})).refused()
    assert learned(limits)[HOUR] == 100, "a refusal has another cause"
    assert await sync(vendor, limits, calls=20) < MINUTE, "a job that fits is not slowed"
    await asyncio.sleep(10 * MINUTE)
    with pytest.raises(VendorLimitReached):
        await read(vendor, limits, patience=5)
    assert not vendor.refused_at, "there is nothing to ask"
    await asyncio.sleep(HOUR)
    assert await sync(vendor, limits, calls=95, workers=1) > 10 * MINUTE, "it was used up before, so the last part is spread"

    vendor, limits = Vendor(per={MINUTE: 100}, announces=True), VendorLimits("test", [Limit(MINUTE, headers=HEADERS)])
    for _ in range(3):
        await sync(vendor, limits, calls=95)
        await asyncio.sleep(MINUTE)
    await asyncio.sleep(HOUR)
    for _ in range(3):  # its answers do not say it any more
        await sync(Vendor(), limits, calls=95)
        await asyncio.sleep(HOUR)
    assert learned(limits)[MINUTE] == 100, "nor to try"


@pytest.mark.parametrize(("said_since", "seconds"), [(False, 0), (True, HOUR)])
@on_virtual_time
async def test_a_refused_call_does_not_count_in_what_the_vendor_said_is_left(said_since: bool, seconds: int) -> None:
    limits, loop = VendorLimits("test", [Limit(HOUR, headers=HEADERS)]), asyncio.get_running_loop()
    other = await acquire({limits: 1})
    other.served(dict(zip(HEADERS, ("100", "1", "3600"), strict=True)))
    refused = await acquire({limits: 1})
    await asyncio.sleep(1)
    if said_since:
        other.served(dict(zip(HEADERS, ("100", "0", "3599"), strict=True)))
    refused.refused()
    other.end()
    await asyncio.sleep(5)
    assert limits.wait(1, loop.time()) == pytest.approx(seconds, abs=10)


@pytest.mark.parametrize("reset", [{HEADERS[2]: "1800"}, {}])
@on_virtual_time
async def test_what_is_left_is_what_the_vendor_says_and_not_what_was_counted(reset: dict[str, str]) -> None:
    """Some calls cost nothing (a 304 of GitHub). When a vendor does not say when a limit starts again, more is left."""
    limits, loop = VendorLimits("test", [Limit(HOUR, headers=HEADERS)]), asyncio.get_running_loop()
    for _ in range(300):
        call = await acquire({limits: 1}, loop.time())
        call.served({HEADERS[0]: "100", HEADERS[1]: "90", **reset})
        call.end()
    call = await acquire({limits: 1})
    call.served({HEADERS[0]: "100", HEADERS[1]: "0", **reset})
    call.end()
    with pytest.raises(VendorLimitReached):  # others spent the rest
        await acquire({limits: 1}, loop.time())


@on_virtual_time
async def test_what_was_spent_of_the_last_window_is_not_missing_in_the_next() -> None:
    limits, loop = VendorLimits("test", [Limit(MINUTE, headers=HEADERS)]), asyncio.get_running_loop()
    (await acquire({limits: 1})).served(dict(zip(HEADERS, ("10", "9", "60"), strict=True)))
    slow = await acquire({limits: 1})
    for _ in range(8):
        await read(Vendor(), limits)
    await asyncio.sleep(MINUTE)
    slow.served(dict(zip(HEADERS, ("10", "8", "60"), strict=True)))
    (await acquire({limits: 1}, loop.time())).end()


@pytest.mark.parametrize("says", [{HEADERS[0]: "0", HEADERS[1]: "0"}, {HEADERS[0]: "100"}, {HEADERS[1]: "0"}])
@on_virtual_time
async def test_headers_that_do_not_say_the_limit_and_what_is_left_are_passed_over(says: dict[str, str]) -> None:
    limits = VendorLimits("test", [Limit(HOUR, 1_000, headers=HEADERS)])
    (await acquire({limits: 1})).served(says)
    (await acquire({limits: 1}, asyncio.get_running_loop().time())).end()
    assert learned(limits) == {HOUR: 1_000}


@pytest.mark.parametrize(("seconds", "says", "after"), [(HOUR, "90", 90), (MINUTE, "7200", MINUTE)])
@on_virtual_time
async def test_a_limit_starts_again_when_the_vendor_says_or_after_its_own_time(seconds: int, says: str, after: int) -> None:
    limits = VendorLimits("test", [Limit(seconds, headers=HEADERS)])
    call = await acquire({limits: 1})
    call.served(dict(zip(HEADERS, ("1", "0", says), strict=True)))
    call.end()
    (await acquire({limits: 1})).end()
    assert asyncio.get_running_loop().time() == pytest.approx(after, abs=1)


@on_virtual_time
async def test_a_call_that_costs_nothing_goes_when_the_limit_is_used_up() -> None:
    limits = VendorLimits("test", [Limit(MINUTE, 5)])
    await sync(Vendor(), limits, calls=5, patience=0)
    (await acquire({limits: 0}, asyncio.get_running_loop().time())).end()


@on_virtual_time
async def test_one_mailboxs_refusal_does_not_hold_up_another() -> None:
    busy, other = (VendorLimits("test", [Limit(MINUTE, 100)]) for _ in range(2))
    (await acquire({busy: 1})).refused(30)
    loop = asyncio.get_running_loop()
    started = loop.time()
    await read(Vendor(), other)
    assert loop.time() - started < 1
    await read(Vendor(), busy)
    assert loop.time() - started >= 30


@pytest.mark.parametrize("known", [{0: 4}, {HOUR: 5_000}, {0: 4, HOUR: 5_000}])
@on_virtual_time
async def test_an_outage_takes_few_calls_and_lowers_no_number(known: dict[int, int]) -> None:
    vendor, limits = Vendor(4, {HOUR: 5_000}), VendorLimits("test", [Limit(*limit) for limit in known.items()])
    await sync(vendor, limits, calls=100, workers=4)
    vendor.down_until = asyncio.get_running_loop().time() + 600
    await sync(vendor, limits, calls=1_000, workers=4)
    assert vendor.served == 1_100
    assert len(vendor.refused_at) <= 4 + 20, "those that were open, then one a minute"
    assert all(learned(limits)[seconds] >= number for seconds, number in known.items())


@on_virtual_time
async def test_a_refusal_of_what_was_served_before_leaves_the_last_raise_alone() -> None:
    limits = VendorLimits("test", [Limit(MINUTE, 100)])
    await sync(Vendor(), limits, calls=300)
    await asyncio.sleep(MINUTE)
    for _ in range(10):
        await read(Vendor(), limits)
    raised = learned(limits)[MINUTE]
    assert raised > 100
    (await acquire({limits: 1})).refused()
    assert learned(limits)[MINUTE] == raised


@on_virtual_time
async def test_a_pause_is_twice_the_last_until_calls_are_served_again() -> None:
    limits, loop = VendorLimits("test", [Limit(guess=4)]), asyncio.get_running_loop()

    async def pause() -> float:
        (await acquire({limits: 1})).refused()
        refused_at = loop.time()
        (await acquire({limits: 1})).end()
        return loop.time() - refused_at

    assert [await pause() for _ in range(20)] == pytest.approx([1, 2, 4, 8, 16, 32, *[60] * 14])
    await sync(Vendor(), limits, calls=100)
    assert await pause() == pytest.approx(1)


@on_virtual_time
async def test_a_pause_is_reported_once_as_time_the_sync_waited(monkeypatch) -> None:
    waited: list[float] = []
    monkeypatch.setattr(vendor_limits, "note_backoff_wait", waited.append)
    limits, loop = VendorLimits("test", [Limit(guess=4)]), asyncio.get_running_loop()
    calls, refused_at = [await acquire({limits: 1}) for _ in range(3)], loop.time()
    for call, wait in zip(calls, (30, 30, 5), strict=True):
        call.refused(wait)
    assert sum(waited) == pytest.approx(30)
    (await acquire({limits: 1})).end()
    assert loop.time() - refused_at == pytest.approx(30), "the shorter wait of another call does not end it"


@on_virtual_time
async def test_the_next_call_goes_when_the_last_was_served_not_when_it_was_read() -> None:
    limits, loop = VendorLimits("test", [Limit(guess=4)]), asyncio.get_running_loop()
    (await acquire({limits: 1})).refused()
    long_mail = await acquire({limits: 1})
    next_one = asyncio.create_task(acquire({limits: 1}))
    await asyncio.sleep(1)
    long_mail.served()
    started = loop.time()
    (await next_one).end()
    assert loop.time() == started


@on_virtual_time
async def test_when_too_many_are_open_the_next_goes_as_soon_as_one_of_them_ended() -> None:
    limits, loop = VendorLimits("test", [Limit(guess=4)]), asyncio.get_running_loop()
    first, _second, one_too_many = [await acquire({limits: 1}) for _ in range(3)]
    one_too_many.refused(30, at_once=True)
    next_one = asyncio.create_task(acquire({limits: 1}))
    await asyncio.sleep(1)
    assert not next_one.done()
    first.served()
    first.end()
    (await next_one).end()
    assert loop.time() < 2, "whatever the vendor says about when"


@on_virtual_time
async def test_a_call_that_has_ended_cannot_be_refused() -> None:
    limits, loop = VendorLimits("test", [Limit(guess=4)]), asyncio.get_running_loop()
    call = await acquire({limits: 1})
    call.end()
    call.refused(30)
    (await acquire({limits: 1}, loop.time())).end()


@on_virtual_time
async def test_after_a_refusal_the_calls_come_back_one_by_one() -> None:
    vendor, limits = Vendor(), VendorLimits("test", [Limit(guess=8)])
    (await acquire({limits: 1})).refused(5)
    calls = [asyncio.create_task(read(vendor, limits)) for _ in range(20)]
    await asyncio.sleep(5.1)
    opened = []
    for _ in range(4):
        opened.append(vendor.open)
        await asyncio.sleep(WORK_S + 0.02)
    await asyncio.gather(*calls)
    assert opened == [1, 2, 4, 8]


@on_virtual_time
async def test_calls_that_were_open_before_a_refusal_do_not_bring_more_back() -> None:
    vendor, limits = Vendor(), VendorLimits("test", [Limit(guess=8), Limit(MINUTE, 100)])
    calls = [await acquire({limits: 1}) for _ in range(6)]
    calls.pop().refused(5)
    for call in calls:
        call.served()
        call.end()
    waiting = [asyncio.create_task(read(vendor, limits)) for _ in range(6)]
    await asyncio.sleep(5.1)
    assert vendor.open == 1
    await asyncio.gather(*waiting)


@on_virtual_time
async def test_a_waiting_call_that_gives_up_passes_its_turn_on() -> None:
    limits = VendorLimits("test", [Limit(guess=1)])
    open_call = await acquire({limits: 1})
    gives_up, next_one = (asyncio.create_task(acquire({limits: 1})) for _ in range(2))
    await asyncio.sleep(1)
    open_call.end()
    gives_up.cancel()
    (await next_one).end()
    assert gives_up.cancelled()
    assert not limits._at_once.used
    assert not limits._open


@on_virtual_time
async def test_calls_that_name_the_same_things_in_another_order_do_not_wait_for_each_other() -> None:
    one, other = (VendorLimits("test", [Limit(guess=1)]) for _ in range(2))
    open_call = await acquire({one: 1, other: 1})
    waiting = [asyncio.create_task(acquire(dict.fromkeys(named, 1))) for named in ((one, other), (other, one))]
    await asyncio.sleep(1)
    open_call.end()
    for call in asyncio.as_completed(waiting, timeout=MINUTE):
        (await call).end()


@on_virtual_time
async def test_a_call_that_waits_for_its_user_does_not_hold_up_the_others_of_the_app(monkeypatch) -> None:
    monkeypatch.setenv("CONNECTOR_RATE_BUDGET_ENABLED", "false")  # it is in Redis
    app = limits_of("app", ("a",), [Limit(guess=8)])
    busy, other = (limits_of("user", ("a", user), [Limit(guess=1)]) for user in ("ana", "ben"))
    _open_call = await acquire({app: 1, busy: 1})
    waiting = asyncio.create_task(acquire({app: 1, busy: 1}))
    await asyncio.sleep(1)
    started = asyncio.get_running_loop().time()
    (await acquire({app: 1, other: 1})).end()
    assert asyncio.get_running_loop().time() == started
    waiting.cancel()


@on_virtual_time
async def test_a_call_that_cannot_go_in_time_is_told_when_it_can() -> None:
    limits = VendorLimits("test", [Limit(guess=1), Limit(HOUR, 1_000)])
    (await acquire({limits: 1})).refused(600)
    now = asyncio.get_running_loop().time()
    with pytest.raises(VendorLimitReached) as reached:
        await acquire({limits: 1}, now + 60)
    assert reached.value.seconds == pytest.approx(600)
    assert asyncio.get_running_loop().time() == now, "there is no point in waiting for it"

    limits = VendorLimits("test", [Limit(MINUTE, 5)])
    await sync(Vendor(), limits, calls=5)
    with pytest.raises(VendorLimitReached) as reached:
        await acquire({limits: 1}, asyncio.get_running_loop().time() + 5)
    assert 40 < reached.value.seconds < 62, "soon enough not to ask the vendor before"


@on_virtual_time
async def test_a_call_is_told_at_once_also_when_a_sync_waits_before_it() -> None:
    limits, loop = VendorLimits("test", [Limit(guess=4)]), asyncio.get_running_loop()
    (await acquire({limits: 1})).refused(300)
    sync_call = asyncio.create_task(acquire({limits: 1}, loop.time() + 900))
    await asyncio.sleep(1)
    asked = loop.time()
    with pytest.raises(VendorLimitReached) as reached:
        await acquire({limits: 1}, asked + 60)
    assert loop.time() == asked
    assert reached.value.seconds == pytest.approx(299)
    (await sync_call).end()


@on_virtual_time
async def test_a_limit_that_was_ready_is_looked_at_again_after_the_wait_for_the_next() -> None:
    user, app = VendorLimits("user", [Limit(guess=4)], narrow=2), VendorLimits("app", [Limit(guess=4)], narrow=1)
    loop, started = asyncio.get_running_loop(), asyncio.get_running_loop().time()
    still_open = await acquire({user: 1})
    (await acquire({app: 1})).refused(20)
    waiting = asyncio.create_task(acquire({user: 1, app: 1}))
    await asyncio.sleep(1)
    still_open.refused(50)
    (await waiting).end()
    assert loop.time() - started == pytest.approx(51, abs=0.1)


@on_virtual_time
async def test_what_an_answer_says_is_left_meanwhile_holds_for_the_call_that_waits() -> None:
    declared, loop = [Limit(guess=2), Limit(HOUR, headers=HEADERS)], asyncio.get_running_loop()
    user, app = VendorLimits("user", declared, narrow=2), VendorLimits("app", declared, narrow=1)
    of_user, of_app, busy = await acquire({user: 1}), await acquire({app: 1}), await acquire({app: 1})
    waiting = asyncio.create_task(acquire({user: 1, app: 1}))
    # It waits for the app's open calls, then for its user, for the app, and for its user again.
    for at, answered, starts_again in ((1, of_user, 40), (20, of_app, 60), (50, of_user, 80)):
        await asyncio.sleep(at - loop.time())
        answered.served(dict(zip(HEADERS, ("10", "0", str(starts_again - at)), strict=True)))
        busy.end()
    (await waiting).end()
    assert loop.time() == pytest.approx(80, abs=0.1)


@on_virtual_time
async def test_asking_about_a_number_opens_no_more_calls_than_the_vendor_serves() -> None:
    limits, loop = VendorLimits("test", [Limit(guess=1), Limit(HOUR, 1)]), asyncio.get_running_loop()
    still_open = await acquire({limits: 1})
    with pytest.raises(VendorLimitReached) as reached:
        await acquire({limits: 1}, loop.time())
    assert reached.value.seconds < MAX_WAIT_S, "one that is open can end soon"
    waiting = asyncio.create_task(acquire({limits: 1}))
    await asyncio.sleep(5)
    assert not waiting.done()
    still_open.end()
    (await waiting).end()
    assert loop.time() == pytest.approx(5, abs=0.1)


@on_virtual_time
async def test_after_that_look_the_calls_come_back_one_by_one_too() -> None:
    user, app = VendorLimits("user", [Limit(guess=4)], narrow=2), VendorLimits("app", [Limit(guess=4)], narrow=1)
    refused, still_open = await acquire({user: 1}), await acquire({user: 1})
    (await acquire({app: 1})).refused(20)
    waiting = asyncio.create_task(acquire({user: 1, app: 1}))
    await asyncio.sleep(1)
    refused.refused(25)
    await asyncio.sleep(35)
    assert not waiting.done(), "the only one that may be open still is"
    still_open.served()
    still_open.end()
    (await waiting).end()


@on_virtual_time
async def test_a_number_is_not_asked_about_during_a_pause() -> None:
    limits, loop = VendorLimits("test", [Limit(guess=8), Limit(HOUR, 5)]), asyncio.get_running_loop()
    for _ in range(5):
        await read(Vendor(), limits)
    limits.paused_until = loop.time() + 300
    waiting = asyncio.create_task(acquire({limits: 1}))
    await asyncio.sleep(290)
    assert limits.wait(1, loop.time()) > 300, "the hour's number still holds"
    (await waiting).end()


@on_virtual_time
async def test_hung_calls_hold_the_others_up_for_one_minute_only() -> None:
    limits, loop = VendorLimits("test", [Limit(guess=4)]), asyncio.get_running_loop()
    _never_read = [await acquire({limits: 1}) for _ in range(4)]
    for _ in range(5):
        await read(Vendor(), limits)
    assert loop.time() < 70, "the first that went anyway showed that the vendor serves more"


@pytest.mark.parametrize("patience", [MAX_WAIT_S, math.inf])
@on_virtual_time
async def test_a_call_that_waits_for_hung_ones_goes_after_a_minute(patience: float) -> None:
    limits, loop = VendorLimits("test", [Limit(guess=1)]), asyncio.get_running_loop()
    _never_read = await acquire({limits: 1})
    for minute in (1, 2):
        _never_read_either = await acquire({limits: 1}, loop.time() + patience)
        assert loop.time() == pytest.approx(minute * MINUTE, abs=1)
        with pytest.raises(VendorLimitReached):
            await acquire({limits: 1}, loop.time())


@on_virtual_time
async def test_calls_too_many_for_the_time_they_have_are_not_sent_to_be_refused() -> None:
    """Many downloads of large mails from one mailbox: Outlook would refuse what is over its four at once."""
    limits, loop = VendorLimits("test", [Limit(guess=4)]), asyncio.get_running_loop()
    most_open = 0

    async def download() -> None:
        nonlocal most_open
        call = await acquire({limits: 1}, loop.time() + 60)
        most_open = max(most_open, limits._at_once.used)
        await asyncio.sleep(25)
        call.end()

    done = await asyncio.gather(*(download() for _ in range(20)), return_exceptions=True)
    assert most_open == 4
    assert [error.seconds for error in done if error] == [20] * 8, "three rounds of four begin within the minute"


@pytest.mark.parametrize("patience", [MAX_WAIT_S, math.inf])
@on_virtual_time
async def test_a_number_that_is_too_low_does_not_hold_the_calls_back(patience: float) -> None:
    vendor, limits = Vendor(per={HOUR: 5_000}), VendorLimits("test", [Limit(guess=8), Limit(HOUR, 100)])
    took = await sync(vendor, limits, calls=4_900, patience=patience)
    assert took < 5 * MINUTE
    assert not vendor.refused_at
    with pytest.raises(VendorLimitReached):
        await sync(vendor, limits, calls=1_000, patience=MAX_WAIT_S)
    assert learned(limits)[HOUR] == 5_000


@pytest.mark.parametrize("patience", [5, math.inf])
@pytest.mark.parametrize("says", [None, 1, 1_800])
@on_virtual_time
async def test_a_number_that_is_right_is_asked_about_less_and_less_often(says: float | None, patience: float) -> None:
    limits, loop = VendorLimits("test", [Limit(guess=8), Limit(HOUR, 5)]), asyncio.get_running_loop()
    for _ in range(5):
        await read(Vendor(), limits)
    limits._windows[-1].proven = 9  # before the vendor lowered it
    asked = []
    while loop.time() < 40 * MINUTE:
        with contextlib.suppress(VendorLimitReached):
            (await acquire({limits: 1}, loop.time() + patience)).refused(says)
            asked.append(loop.time())
        await asyncio.sleep(5)
    assert learned(limits) == {0: 8, HOUR: 5}
    times = sum(at < 40 * MINUTE for at in asked)
    assert times <= (2 if says == 1_800 else 6), "at first, then 2, 4, 8 and 16 minutes later; or when the vendor said"


@on_virtual_time
async def test_the_last_part_is_spread_once_the_vendor_confirmed_the_number() -> None:
    vendor, limits, loop = Vendor(per={HOUR: 1_000}), VendorLimits("test", [Limit(HOUR, 1_000)]), asyncio.get_running_loop()
    assert await sync(vendor, limits, calls=1_000) < MINUTE, "a job that fits is not slowed for a number nobody confirmed"
    late = await asyncio.gather(*(read(vendor, limits, patience=10) for _ in range(16)), return_exceptions=True)
    assert [type(error) for error in late] == [VendorLimitReached] * 16
    assert len(vendor.refused_at) == 1, "one of them asked the vendor"

    await asyncio.sleep(1.1 * HOUR)
    assert await sync(vendor, limits, calls=800) < MINUTE
    began, longest = loop.time(), 0.0
    while loop.time() < began + 30 * MINUTE:
        asked = loop.time()
        await read(vendor, limits, patience=10)
        longest = max(longest, loop.time() - asked)
    assert 10 <= longest < 11, "and nobody gives up over it"
    assert len(vendor.refused_at) == 1

    vendor, limits = Vendor(per={MINUTE: 100}), VendorLimits("test", [Limit(MINUTE, 100)])
    assert 50 < await sync(vendor, limits, calls=100) < 61, "for a minute it need not be confirmed"


@on_virtual_time
async def test_a_first_refusal_says_how_many_a_second_but_nothing_of_a_longer_limit() -> None:
    vendor, limits = Vendor(per={1: 9}), VendorLimits("test", [Limit(1), Limit(MINUTE, 100)])
    await sync(vendor, limits, calls=15)
    assert vendor.refused_at[0] == vendor.refused_at[-1]
    assert learned(limits) == {1: pytest.approx(9, abs=1), MINUTE: 100}

    for limit, knows in ((Limit(HOUR), {}), (Limit(MINUTE), {}), (Limit(HOUR, 1_000), {HOUR: 1_000})):
        limits = VendorLimits("test", [limit])
        await sync(Vendor(), limits, calls=5)
        await asyncio.sleep(2)
        (await acquire({limits: 1})).refused()
        assert learned(limits) == knows, "five an hour would be a costly mistake"


class TestWhatIsKept:
    @pytest.fixture(autouse=True)
    def redis(self) -> Iterator[FakeRedisConnectionProvider]:
        provider = FakeRedisConnectionProvider(key_namespace="ns")
        set_shared_budget(RedisRateBudget(provider))
        yield provider
        set_shared_budget(None)

    async def test_the_next_process_starts_from_what_was_learned(self, redis: FakeRedisConnectionProvider) -> None:
        declared, key = [Limit(guess=8), Limit(HOUR, 1_000)], ("app-1", "ana@contoso.com")
        limits = limits_of("mailbox", key, declared)
        calls = [await acquire({limits: 1}) for _ in range(3)]
        calls.pop().refused(at_once=True)
        await limits._storing

        (stored,) = await redis.get_client().keys("*")
        assert stored.startswith("ns:")
        assert "ana" not in stored, "the key can be somebody's address"
        assert 0 < await redis.get_client().ttl(stored) <= 7 * DAY
        vendor_limits._by_loop.clear()
        again = limits_of("mailbox", key, declared)
        assert again is not limits
        (await acquire({again: 1})).end()
        assert learned(again) == {0: 4, HOUR: 1_000}

    async def test_a_first_call_that_gives_up_while_they_are_read_does_not_lose_them(self, monkeypatch) -> None:
        async def slowly(_name: str) -> dict[str, float]:
            await asyncio.sleep(0.01)
            return {"0": 2}

        monkeypatch.setattr(vendor_limits.shared_budget(), "recall", slowly)
        limits = limits_of("mailbox", ("a",), [Limit(guess=8)])
        gives_up = asyncio.create_task(acquire({limits: 1}))
        await asyncio.sleep(0)
        gives_up.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await gives_up
        (await acquire({limits: 1})).end()
        assert learned(limits) == {0: 2}

    @pytest.mark.parametrize("kept", ["[]", "null", "4", "not json", '{"0": null}', '{"0": "4"}', '{"0": 0}', '{"0": NaN}'])
    async def test_what_cannot_be_read_is_passed_over(self, redis: FakeRedisConnectionProvider, kept: str) -> None:
        declared, budget = [Limit(guess=8)], vendor_limits.shared_budget()
        limits = limits_of("mailbox", ("a",), declared)
        await redis.get_client().set(budget._learned_key(limits._stored_as), kept)
        (await acquire({limits: 1})).end()
        assert learned(limits) == {0: 8}
        assert budget._available(), "Redis answered"

    @on_virtual_time
    async def test_an_outage_neither_loses_nor_replaces_what_was_learned(self, redis: FakeRedisConnectionProvider, monkeypatch) -> None:
        budget, get_client = vendor_limits.shared_budget(), redis.get_client
        limits = limits_of("mailbox", ("a",), [Limit(guess=8), Limit(HOUR, 1_000)])
        key = budget._learned_key(limits._stored_as)
        await get_client().set(key, '{"0": 3, "3600": 500}')
        monkeypatch.setattr(redis, "get_client", lambda: 1 / 0)
        calls = [await acquire({limits: 1}) for _ in range(3)]
        calls.pop().refused(at_once=True)
        assert (learned(limits), limits._storing) == ({0: 4, HOUR: 1_000}, None)

        monkeypatch.setattr(redis, "get_client", get_client)
        budget._skip_until = 0.0
        (await acquire({limits: 1})).end()
        assert learned(limits) == {0: 3, HOUR: 500}, "read as soon as it can be"

        monkeypatch.setattr(redis, "get_client", lambda: 1 / 0)
        limits._at_once.value = 2
        calls.pop().served()
        await limits._storing
        monkeypatch.setattr(redis, "get_client", get_client)
        budget._skip_until = 0.0
        calls.pop().served()
        await limits._storing
        assert await get_client().get(key) in ('{"0": 2, "3600": 500}', b'{"0": 2, "3600": 500}')

    async def test_without_redis_it_starts_from_the_published_number(self, redis: FakeRedisConnectionProvider, monkeypatch) -> None:
        monkeypatch.setattr(redis, "get_client", lambda: 1 / 0)
        limits = limits_of("mailbox", ("a",), [Limit(guess=8)])
        calls = [await acquire({limits: 1}) for _ in range(3)]
        calls.pop().refused(at_once=True)
        assert learned(limits) == {0: 4}

    def test_calls_of_one_loop_share_their_limits_until_nobody_uses_them(self) -> None:
        async def main() -> VendorLimits:
            limits = limits_of("mailbox", ("a",), [Limit(guess=1), Limit(HOUR, 1_000)])
            assert limits_of("mailbox", ("a",), []) is limits
            assert limits_of("mailbox", ("b",), []) is not limits
            call = await acquire({limits: 1})
            await asyncio.sleep(2 * HOUR)
            assert limits_of("mailbox", ("b",), [])
            assert limits_of("mailbox", ("a",), []) is limits, "its call is still open"
            call.end()
            await asyncio.sleep(HOUR / 2)
            _ = limits_of("mailbox", ("b",), [])
            assert limits_of("mailbox", ("a",), []) is limits, "its hour is not over"
            await asyncio.sleep(2 * HOUR)
            _ = limits_of("mailbox", ("b",), [])
            assert limits_of("mailbox", ("a",), []) is not limits
            return limits

        async def three() -> list[str]:
            for key, pause in (("a", 0), ("b", 500), ("a", 200), ("c", 0)):
                _ = limits_of("mailbox", (key,), [])
                await asyncio.sleep(pause)
            return [key for _, (key,) in vendor_limits._by_loop[asyncio.get_running_loop()]]

        assert run_on_virtual_time(three) == ["a", "c"], "b was not used for ten minutes"
        first, second = run_on_virtual_time(main), run_on_virtual_time(main)
        assert first is not second
        assert len(vendor_limits._by_loop) <= 1, "a closed loop's limits go with it"


class Body(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"mail"


class CutOff(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"Application is over"
        raise httpx.ReadError("the connection is gone")


class TestRequests:
    """An httpx request: ``limit_request``, then ``send_within_limits`` for each attempt."""

    @staticmethod
    def request(limits: VendorLimits) -> httpx.Request:
        request = httpx.Request("GET", "https://vendor.test/mail")
        limit_request(request, limits)
        return request

    @staticmethod
    async def send(request: httpx.Request, status: int = 200, **kwargs: object) -> httpx.Response:
        async def answer() -> httpx.Response:
            return httpx.Response(status, request=request, **kwargs)

        return await send_within_limits(request, answer)

    async def test_a_request_without_limits_is_just_sent(self) -> None:
        assert (await self.send(httpx.Request("GET", "https://vendor.test/"), 429)).status_code == 429

    @on_virtual_time
    async def test_the_vendor_is_not_asked_when_the_wait_is_too_long(self) -> None:
        limits = VendorLimits("test", [Limit(guess=4), Limit(HOUR, 1_000)])
        assert (await self.send(self.request(limits), 429, headers={"Retry-After": "900"})).status_code == 429
        await asyncio.sleep(0.5)

        refused = await self.send(self.request(limits))

        assert (refused.status_code, refused.headers["Retry-After"]) == (429, "900")
        assert limits._at_once.used == 0

    @pytest.mark.parametrize(("pause", "longer", "mailbox_too", "status", "at"), [
        (30, 0, 0, 200, 31), (30, 20, 0, 200, 41), (30, 0, 20, 200, 41), (80, 0, 0, 429, 20), (30, 0, 60, 429, 31),
    ])
    @on_virtual_time
    async def test_an_account_that_was_paused_meanwhile_is_waited_for_too(
        self, pause: int, longer: int, mailbox_too: int, status: int, at: int
    ) -> None:
        """Paused after 1 s, while the request waits 20 s for its mailbox, which can be paused again while it waits for that."""
        limits, policy, loop = VendorLimits("test", [Limit(guess=4)]), ResiliencePolicy(max_delay=100), asyncio.get_running_loop()
        (await acquire({limits: 1})).refused(20)
        request, started = self.request(limits), loop.time()
        also_wait_for(request, policy.paused_until)
        sending = asyncio.create_task(self.send(request))
        await asyncio.sleep(1)
        policy.pause(pause)
        await asyncio.sleep(20)
        policy.pause(longer)
        if mailbox_too:
            limits.paused_until = loop.time() + mailbox_too
        assert (await sending).status_code == status
        assert loop.time() - started == pytest.approx(max(at, 21), abs=1)
        assert limits._at_once.used == 0

    @on_virtual_time
    async def test_all_attempts_of_a_request_wait_a_minute_together(self) -> None:
        limits, loop = VendorLimits("test", [Limit(guess=4)]), asyncio.get_running_loop()
        request, started = self.request(limits), loop.time()
        for _ in range(4):
            response = await self.send(request, 429, headers={"Retry-After": "25"})
        assert response.status_code == 429
        assert loop.time() - started <= MAX_WAIT_S

    @on_virtual_time
    async def test_its_minute_begins_when_it_is_sent(self) -> None:
        limits = VendorLimits("test", [Limit(guess=4)])
        request = self.request(limits)
        await asyncio.sleep(2 * MAX_WAIT_S)  # it was held up before: for the connector's own rate limit, say
        (await acquire({limits: 1})).refused(MAX_WAIT_S - 1)
        assert (await self.send(request)).status_code == 200

    @on_virtual_time
    async def test_a_syncs_request_waits_for_longer(self) -> None:
        limits = VendorLimits("test", [Limit(guess=4)])
        (await acquire({limits: 1})).refused(800)
        assert (await self.send(self.request(limits))).status_code == 429, "somebody waits for this one"
        _ = set_run_sync_id("run-1")
        assert (await self.send(self.request(limits))).status_code == 200
        (await acquire({limits: 1})).refused(1_000)
        assert (await self.send(self.request(limits))).status_code == 429, "but not for ever"

    async def test_a_refusal_that_breaks_off_is_a_refusal_all_the_same(self) -> None:
        limits = VendorLimits("test", [Limit(guess=4)])
        response = await self.send(self.request(limits), 429, stream=CutOff(), headers={"Retry-After": "5"})
        assert (response.status_code, response.headers["Retry-After"], await response.aread()) == (429, "5", b"")
        assert limits._at_once.used == 0

    @pytest.mark.parametrize("ends", ["read", "closed", "dropped"])
    async def test_a_call_is_open_until_its_body_is_done_with(self, ends: str) -> None:
        limits = VendorLimits("test", [Limit(guess=4)])
        response = await self.send(self.request(limits), stream=Body())
        assert limits._at_once.used == 1
        if ends == "read":
            assert await response.aread() == b"mail"
        elif ends == "closed":
            await response.aclose()
        else:
            del response  # the client left before the first byte
            gc.collect()
            await asyncio.sleep(0)
        assert limits._at_once.used == 0

    async def test_a_request_that_fails_gives_its_place_back(self) -> None:
        limits = VendorLimits("test", [Limit(guess=4)])

        async def fail() -> httpx.Response:
            raise httpx.ReadTimeout("no answer")

        with pytest.raises(httpx.ReadTimeout):
            await send_within_limits(self.request(limits), fail)
        assert limits._at_once.used == 0

    async def test_a_failure_at_the_vendor_is_no_call_served(self) -> None:
        limits = VendorLimits("test", [Limit(guess=4)])
        assert (await self.send(self.request(limits), 503)).status_code == 503
        assert (limits._at_once.used, limits._at_once.proven) == (0, 0)

    async def test_a_request_can_spend_a_users_limits_and_the_apps(self) -> None:
        user, app = VendorLimits("user", [Limit(guess=4)]), VendorLimits("app", [Limit(MINUTE, 100)])
        request = self.request(user)
        limit_request(request, app, points=5)
        response = await self.send(request, stream=Body())
        assert [limits._all[-1].used for limits in (user, app)] == [1, 5]
        await response.aclose()

    async def test_a_refusal_that_names_the_limit_is_taken_at_its_word(self) -> None:
        limits = VendorLimits("test", [Limit(guess=8), Limit(1, 3)])
        _open = [await acquire({limits: 1}) for _ in range(2)]
        await self.send(self.request(limits), 429, text="Application is over its MailboxConcurrency limit.")
        assert learned(limits) == {0: 4, 1: 3}, "though the three of the second were used up as well"


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("7", 7), ("0.5", 0.5), ("-3", None), ("", None), (None, None), ("soon", None), ("nan", None), ("99999999", DAY),
        ("Fri, 99999999999999999999 Dec 2026 00:00:00 GMT", None),
        (lambda at: str(int(at.timestamp())), 90), (lambda at: str(int(at.timestamp() * 1000)), 90),
        (lambda at: at.isoformat(), 90), (lambda at: at.strftime("%Y-%m-%dT%H:%MZ"), 90), (format_datetime, 90),
        (lambda _: "Wed, 21 Oct 2015 07:28:00 GMT", 0),
    ],
)  # fmt: skip
def test_seconds_until_reads_every_form_vendors_use(value: object, seconds: float | None) -> None:
    text = value(datetime.now(UTC) + timedelta(seconds=90)) if callable(value) else value
    found = seconds_until(text)
    early = 60 if text and re.fullmatch(r".*T\d\d:\d\dZ", text) else 1  # a form without seconds, or parts of one
    # The clock moves on while the test runs.
    assert found == seconds or (callable(value) and seconds is not None and seconds - early - 1 <= found <= seconds)
