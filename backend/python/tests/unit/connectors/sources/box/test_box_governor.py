"""The Box rate and budget governor, on a virtual-time event loop: time moves on only when every task waits, so a
minute of Box traffic takes milliseconds and every timestamp is exact.

Box is a fake: each call records when it started, as whom and as what, and answers what the test stages (a 429 with a
Retry-After, a 503, or success after a fixed latency).
"""

from __future__ import annotations

import asyncio
import contextvars
import heapq
import random
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Optional

import pytest
from box_sdk_gen.box.errors import BoxAPIError, BoxSDKError, RequestInfo, ResponseInfo

from app.connectors.sources.box import governor as gov
from app.connectors.sources.box.governor import (
    BreakerOpen,
    BudgetExhausted,
    BudgetLedger,
    CallClass,
    Failure,
    GovernorSettings,
    RateGovernor,
    Throttled,
    box_outcome,
    call_class,
    process_share,
)
from tests.support.config_double import bridge_cas_class

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

START = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)


class VirtualTimeLoop(asyncio.SelectorEventLoop):
    """When nothing is ready to run, time jumps to the next timer instead of sleeping."""

    def __init__(self) -> None:
        super().__init__()
        self._virtual = 0.0

    def time(self) -> float:
        return self._virtual

    def _run_once(self) -> None:
        while self._scheduled and self._scheduled[0]._cancelled:
            handle = heapq.heappop(self._scheduled)
            handle._scheduled = False
            self._timer_cancelled_count -= 1
        if not self._ready and self._scheduled:
            self._virtual = max(self._virtual, self._scheduled[0]._when)
        super()._run_once()


def vrun(coro: Coroutine[Any, Any, Any]) -> Any:  # noqa: ANN401
    loop = VirtualTimeLoop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class LoopClock:
    """The governor's clock on the virtual loop."""

    def __init__(self, start: datetime = START) -> None:
        self.start = start

    def monotonic(self) -> float:
        try:
            return asyncio.get_running_loop().time()
        except RuntimeError:
            return 0.0

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))

    def utc_now(self) -> datetime:
        return self.start + timedelta(seconds=self.monotonic())


class Box429(Exception):
    def __init__(self, retry_after: Optional[float]) -> None:
        super().__init__("429")
        self.retry_after = retry_after


class Box503(Exception):
    pass


def classify(error: BaseException) -> gov.Outcome:
    if isinstance(error, Box429):
        return gov.Outcome(Failure.THROTTLED, "429", error.retry_after)
    if isinstance(error, Box503):
        return gov.Outcome(Failure.SERVER, "503")
    return gov.Outcome(Failure.FINAL, "error")


class FakeBox:
    """Records every call it is sent; ``answer(identity, cls, now)`` decides each: None (success) or an exception."""

    def __init__(self, latency: float = 0.02) -> None:
        self.latency = latency
        self.calls: list[tuple[float, str, CallClass]] = []
        self.in_flight = 0
        self.peak_in_flight = 0
        self.answer: Callable[[str, CallClass, float], Optional[BaseException]] = lambda i, c, t: None

    def fn(self, identity: str, cls: CallClass) -> Callable[[], Coroutine[Any, Any, str]]:
        async def call() -> str:
            now = asyncio.get_running_loop().time()
            self.calls.append((now, identity, cls))
            self.in_flight += 1
            self.peak_in_flight = max(self.peak_in_flight, self.in_flight)
            try:
                await asyncio.sleep(self.latency)
                error = self.answer(identity, cls, now)
                if error is not None:
                    raise error
                return "ok"
            finally:
                self.in_flight -= 1
        return call

    def times(self, identity: Optional[str] = None, cls: Optional[CallClass] = None) -> list[float]:
        return [t for t, i, c in self.calls if (identity is None or i == identity) and (cls is None or c == cls)]


def governor(**kwargs: Any) -> RateGovernor:  # noqa: ANN401
    kwargs.setdefault("clock", LoopClock())
    kwargs.setdefault("classify", classify)
    kwargs.setdefault("rng", random.Random(7))
    per_identity = kwargs.pop("per_identity", 600.0)
    global_rate = kwargs.pop("global_rate", 3000.0)
    return RateGovernor(per_identity, global_rate, gov.WEIGHTS, kwargs.pop("cap", None), kwargs.pop("clock"), **kwargs)


def max_in_window(times: list[float], window: float = 60.0) -> int:
    times = sorted(times)
    best, start = 0, 0
    for end, t in enumerate(times):
        while t - times[start] >= window:
            start += 1
        best = max(best, end - start + 1)
    return best


async def call_many(g: RateGovernor, box: FakeBox, identity: str, cls: CallClass, n: int) -> list[Any]:
    return await asyncio.gather(*(g.run(identity, cls, box.fn(identity, cls)) for _ in range(n)), return_exceptions=True)


async def steady(g: RateGovernor, box: FakeBox, identity: str, cls: CallClass, until: float, workers: int = 16) -> None:
    """``workers`` callers that keep calling as ``identity`` until ``until`` (virtual seconds)."""
    loop = asyncio.get_running_loop()

    async def worker() -> None:
        while loop.time() < until:
            try:
                await g.run(identity, cls, box.fn(identity, cls))
            except Exception:
                await asyncio.sleep(0.01)

    await asyncio.gather(*(worker() for _ in range(workers)))


# ---- buckets ---------------------------------------------------------------------------------------------

class TestBuckets:
    def test_no_identity_and_no_minute_goes_above_its_rate(self) -> None:
        """Five identities flood the governor for three minutes: each stays at or under 600 in every 60 s window,
        all of them together at or under the global 1,200, and the rate is used (not throttled far below it)."""
        async def main() -> FakeBox:
            box, g = FakeBox(), governor(per_identity=600, global_rate=1200, max_concurrency=64)
            await asyncio.gather(*(steady(g, box, f"u-{n}", CallClass.BULK, 180.0) for n in range(5)))
            return box

        box = vrun(main())
        for n in range(5):
            peak = max_in_window(box.times(f"u-{n}"))
            assert peak <= 600, (n, peak)
        assert max_in_window(box.times()) <= 1200
        assert 1100 <= len([t for t in box.times() if 60 <= t < 120]) <= 1200

    def test_one_identity_alone_uses_its_rate(self) -> None:
        async def main() -> FakeBox:
            box, g = FakeBox(), governor(per_identity=600)
            await steady(g, box, "u-1", CallClass.BULK, 180.0)
            return box

        box = vrun(main())
        assert max_in_window(box.times("u-1")) <= 600
        assert len([t for t in box.times("u-1") if 60 <= t < 120]) >= 580

    @pytest.mark.parametrize("rate", [60, 75, 1000])
    def test_any_rate_holds_in_every_window(self, rate: int) -> None:
        async def main() -> FakeBox:
            box, g = FakeBox(latency=0.001), governor(per_identity=rate, max_concurrency=64)
            await steady(g, box, "u-1", CallClass.BULK, 150.0, workers=64)
            return box

        assert max_in_window(vrun(main()).times("u-1")) <= rate


# ---- 429 -------------------------------------------------------------------------------------------------

class TestRetryAfter:
    def test_retry_after_pause(self) -> None:
        """Alice is answered 429 with Retry-After 20 once: no call goes to her for 20 s (to 24 s with the jitter),
        then she goes on; Bob goes on all along."""
        state = {"thrown": None}

        def answer(identity: str, cls: CallClass, now: float) -> Optional[BaseException]:
            if identity == "u-alice" and now >= 5.0 and state["thrown"] is None:
                state["thrown"] = now
                return Box429(20.0)
            return None

        async def main() -> FakeBox:
            box, g = FakeBox(), governor()
            box.answer = answer
            await asyncio.gather(steady(g, box, "u-alice", CallClass.BULK, 60.0),
                                 steady(g, box, "u-bob", CallClass.BULK, 60.0))
            return box

        box = vrun(main())
        thrown = state["thrown"]
        assert thrown is not None
        alice = box.times("u-alice")
        paused = [t for t in alice if thrown < t < thrown + 20.0]
        assert paused == []
        resumed = min(t for t in alice if t > thrown)
        assert 20.0 <= resumed - thrown <= 24.0 + 0.1
        assert len([t for t in box.times("u-bob") if thrown < t < thrown + 20.0]) > 100

    def test_no_retry_after_pauses_five_seconds(self) -> None:
        state = {"thrown": None}

        def answer(identity: str, cls: CallClass, now: float) -> Optional[BaseException]:
            if now >= 1.0 and state["thrown"] is None:
                state["thrown"] = now
                return Box429(None)
            return None

        async def main() -> FakeBox:
            box, g = FakeBox(), governor()
            box.answer = answer
            await steady(g, box, "u-alice", CallClass.BULK, 20.0)
            return box

        box = vrun(main())
        thrown = state["thrown"]
        resumed = min(t for t in box.times("u-alice") if t > thrown)
        assert 5.0 <= resumed - thrown <= 6.0 + 0.1

    @pytest.mark.parametrize("headers", [{"retry-after": "20"}, {"Retry-After": "20"}, {"RETRY-AFTER": "20"}])
    def test_box_s_429_is_read_in_whatever_case(self, headers: dict[str, str]) -> None:
        """Box sends ``retry-after`` in lower case."""
        error = BoxAPIError(RequestInfo("GET", "u", {}, {}), ResponseInfo(429, headers), "429")
        assert box_outcome(error) == gov.Outcome(Failure.THROTTLED, "429", 20.0)

    @pytest.mark.parametrize(("status", "failure"), [(503, Failure.SERVER), (500, Failure.SERVER), (404, Failure.FINAL),
                                                     (403, Failure.FINAL), (401, Failure.FINAL)])
    def test_box_s_answers_are_classified(self, status: int, failure: Failure) -> None:
        error = BoxAPIError(RequestInfo("GET", "u", {}, {}), ResponseInfo(status, {}), str(status))
        assert box_outcome(error).failure is failure
        assert box_outcome(BoxSDKError(message="connection dropped")).failure is Failure.NETWORK

    def test_a_throttled_call_is_tried_five_times_then_handed_back(self) -> None:
        async def main() -> tuple[FakeBox, Any]:
            box, g = FakeBox(), governor()
            box.answer = lambda i, c, t: Box429(3.0)
            result = await call_many(g, box, "u-1", CallClass.BULK, 1)
            return box, result[0]

        box, result = vrun(main())
        assert isinstance(result, Box429) and len(box.calls) == gov.THROTTLED_TRIES

    def test_a_preview_is_not_held_longer_than_a_minute(self) -> None:
        """A 429 asking for 100 s: the preview gets the 429 at once, and a later preview is answered Throttled, not
        made to wait; bulk calls of the identity wait the pause out."""
        async def main() -> tuple[Any, Any, list[float]]:
            box, g = FakeBox(), governor()
            box.answer = lambda i, c, t: Box429(100.0) if t < 1.0 else None
            first = (await call_many(g, box, "u-1", CallClass.INTERACTIVE, 1))[0]
            second = (await call_many(g, box, "u-1", CallClass.INTERACTIVE, 1))[0]
            await call_many(g, box, "u-1", CallClass.BULK, 1)
            return first, second, box.times(cls=CallClass.BULK)

        first, second, bulk = vrun(main())
        assert isinstance(first, Box429)
        assert isinstance(second, Throttled) and second.status == 429 and second.retry_after > 60
        assert bulk and bulk[0] >= 100.0


class TestGlobalPause:
    def test_global_pause(self) -> None:
        """Alice, Bob and Carol are throttled within a minute (Retry-After 10, 20 and 30): nobody, Dave included, is
        sent a call for the shortest, 10 s."""
        thrown: dict[str, float] = {}
        waits = {"u-alice": 10.0, "u-bob": 20.0, "u-carol": 30.0}
        due = {"u-alice": 2.0, "u-bob": 4.0, "u-carol": 6.0}

        def answer(identity: str, cls: CallClass, now: float) -> Optional[BaseException]:
            if identity in waits and now >= due[identity] and identity not in thrown:
                thrown[identity] = now
                return Box429(waits[identity])
            return None

        async def main() -> FakeBox:
            box, g = FakeBox(), governor()
            box.answer = answer
            await asyncio.gather(*(steady(g, box, u, CallClass.BULK, 40.0, workers=4)
                                   for u in ("u-alice", "u-bob", "u-carol", "u-dave")))
            return box

        box = vrun(main())
        third = thrown["u-carol"]
        dave = box.times("u-dave")
        assert [t for t in dave if third < t < third + 10.0] == []
        assert any(third + 10.0 <= t < third + 12.0 for t in dave)

    def test_two_identities_throttled_pause_only_themselves(self) -> None:
        thrown: dict[str, float] = {}

        def answer(identity: str, cls: CallClass, now: float) -> Optional[BaseException]:
            if identity in ("u-alice", "u-bob") and now >= 2.0 and identity not in thrown:
                thrown[identity] = now
                return Box429(10.0)
            return None

        async def main() -> FakeBox:
            box, g = FakeBox(), governor()
            box.answer = answer
            await asyncio.gather(*(steady(g, box, u, CallClass.BULK, 20.0, workers=4)
                                   for u in ("u-alice", "u-bob", "u-dave")))
            return box

        box = vrun(main())
        last = max(thrown.values())
        assert len([t for t in box.times("u-dave") if last < t < last + 10.0]) > 50


class TestAimd:
    def test_aimd(self) -> None:
        """Ten calls in flight are answered 429 together: one halving, not ten. Each later window halves again, never
        below a tenth. Five clean minutes later it grows by 5 % a minute, back to the configured rate."""
        async def main() -> list[tuple[float, float]]:
            box, g = FakeBox(latency=0.5), governor(per_identity=600, max_concurrency=32)
            storm = {"until": 0.0}
            box.answer = lambda i, c, t: Box429(10.0) if t < storm["until"] else None
            rates: list[tuple[float, float]] = []
            storm["until"] = 0.4
            await call_many(g, box, "u-1", CallClass.BULK, 10)
            rates.append((asyncio.get_running_loop().time(), g.snapshot()["lanes"]["u-1"]["rate"]))
            for _ in range(6):
                storm["until"] = asyncio.get_running_loop().time() + 0.4
                await call_many(g, box, "u-1", CallClass.BULK, 1)
                rates.append((asyncio.get_running_loop().time(), g.snapshot()["lanes"]["u-1"]["rate"]))
            storm["until"] = 0.0
            await asyncio.sleep(5 * 60 + 60 * 60)
            await call_many(g, box, "u-1", CallClass.BULK, 1)
            rates.append((asyncio.get_running_loop().time(), g.snapshot()["lanes"]["u-1"]["rate"]))
            return rates

        rates = [r for _, r in vrun(main())]
        assert rates[0] == pytest.approx(300.0)
        assert min(rates) >= 60.0 - 1e-6 and rates[-2] == pytest.approx(60.0)
        assert rates[-1] == pytest.approx(600.0)

    def test_aimd_and_breaker_under_storm(self) -> None:
        """A 2-minute storm (every call 429, Retry-After 30) under steady load: the rate never
        drops below a tenth, the breaker never opens (429s do not count), and within 60 minutes the rate is back."""
        async def main() -> tuple[list[float], set[str], float]:
            box, g = FakeBox(), governor(per_identity=600)
            box.answer = lambda i, c, t: Box429(30.0) if 10.0 <= t < 130.0 else None
            seen_rates: list[float] = []
            states: set[str] = set()

            async def watch() -> None:
                while asyncio.get_running_loop().time() < 70 * 60:
                    lane = g.snapshot()["lanes"].get("u-1")
                    if lane:
                        seen_rates.append(lane["rate"])
                        states.add(lane["breaker"])
                    await asyncio.sleep(5.0)

            await asyncio.gather(steady(g, box, "u-1", CallClass.BULK, 70 * 60, workers=4), watch())
            back = g.snapshot()["lanes"]["u-1"]["rate"]
            return seen_rates, states, back

        rates, states, back = vrun(main())
        assert min(rates) >= 60.0 - 1e-6
        assert states == {"closed"}
        assert back == pytest.approx(600.0)


# ---- classes ---------------------------------------------------------------------------------------------

def p95(samples: list[float]) -> float:
    return statistics.quantiles(samples, n=20)[-1]


async def previews(g: RateGovernor, box: FakeBox, identity: str, every: float, until: float, cls: CallClass) -> list[float]:
    loop = asyncio.get_running_loop()
    waits: list[float] = []

    async def one() -> None:
        asked = loop.time()
        await g.run(identity, cls, box.fn(identity, cls))
        waits.append(loop.time() - asked - box.latency)

    tasks = []
    while loop.time() < until:
        tasks.append(asyncio.create_task(one()))
        await asyncio.sleep(every)
    await asyncio.gather(*tasks)
    return waits


class TestPriority:
    def test_priority_classes(self) -> None:
        """A crawl keeps the owner's identity at its full rate, and previews arrive at 0.5 a second for two
        minutes: a preview's governor wait has a p95 of at most 500 ms."""
        async def main() -> list[float]:
            box, g = FakeBox(), governor(per_identity=600)
            crawl = asyncio.create_task(steady(g, box, "u-owner", CallClass.BULK, 130.0, workers=32))
            await asyncio.sleep(5.0)
            waits = await previews(g, box, "u-owner", 2.0, 125.0, CallClass.INTERACTIVE)
            await crawl
            return waits

        waits = vrun(main())
        assert len(waits) >= 55
        assert p95(waits) <= 0.5, p95(waits)

    def test_a_single_queue_fails_the_same_gate(self) -> None:
        """Negative control: previews queued with the crawl in one FIFO class wait behind it."""
        async def main() -> list[float]:
            box, g = FakeBox(), governor(per_identity=600)
            crawl = asyncio.create_task(steady(g, box, "u-owner", CallClass.BULK, 130.0, workers=32))
            await asyncio.sleep(5.0)
            waits = await previews(g, box, "u-owner", 2.0, 125.0, CallClass.BULK)
            await crawl
            return waits

        assert p95(vrun(main())) > 0.5

    def test_previews_take_at_most_a_fifth_and_the_crawl_still_moves(self) -> None:
        """Previews and a crawl both flood one identity: previews get at most 20 % of its calls, and the crawl the
        rest (it is not starved)."""
        async def main() -> FakeBox:
            box, g = FakeBox(), governor(per_identity=600)
            await asyncio.gather(steady(g, box, "u-1", CallClass.INTERACTIVE, 120.0, workers=16),
                                 steady(g, box, "u-1", CallClass.BULK, 120.0, workers=16))
            return box

        box = vrun(main())
        window = [c for t, i, c in box.calls if 30 <= t < 90]
        share = window.count(CallClass.INTERACTIVE) / len(window)
        assert 0.15 <= share <= 0.2 + 0.01, share
        assert window.count(CallClass.BULK) >= 0.75 * len(window)

    def test_weights_share_a_busy_identity(self) -> None:
        """INCREMENTAL, BULK_INDEX and BULK all queued: they are served about 3:2:1."""
        async def main() -> FakeBox:
            box, g = FakeBox(), governor(per_identity=600)
            await asyncio.gather(*(steady(g, box, "u-1", c, 120.0, workers=16)
                                   for c in (CallClass.INCREMENTAL, CallClass.BULK_INDEX, CallClass.BULK)))
            return box

        window = [c for t, i, c in vrun(main()).calls if 30 <= t < 90]
        n = {c: window.count(c) / len(window) for c in (CallClass.INCREMENTAL, CallClass.BULK_INDEX, CallClass.BULK)}
        assert n[CallClass.INCREMENTAL] == pytest.approx(0.5, abs=0.03)
        assert n[CallClass.BULK_INDEX] == pytest.approx(1 / 3, abs=0.03)
        assert n[CallClass.BULK] == pytest.approx(1 / 6, abs=0.03)

    def test_a_preview_has_slots_of_its_own(self) -> None:
        """Slow bulk calls hold every one of the maxConcurrency slots: a preview still goes at once."""
        async def main() -> tuple[float, int]:
            box, g = FakeBox(latency=30.0), governor(per_identity=6000, max_concurrency=8)
            crawl = asyncio.create_task(call_many(g, box, "u-1", CallClass.BULK, 40))
            await asyncio.sleep(1.0)
            fast = FakeBox(latency=0.01)
            asked = asyncio.get_running_loop().time()
            await g.run("u-1", CallClass.INTERACTIVE, fast.fn("u-1", CallClass.INTERACTIVE))
            waited = asyncio.get_running_loop().time() - asked
            await crawl
            return waited, box.peak_in_flight

        waited, peak = vrun(main())
        assert waited < 0.5 and peak == 8


# ---- breaker ---------------------------------------------------------------------------------------------

class TestBreaker:
    def test_breaker(self) -> None:
        """60 % of the owner's calls answer 503 for two minutes: the breaker opens and bulk work is refused without a
        call to Box; INCREMENTAL goes on at a tenth. Box recovers; after 60 s five probes pass and it closes."""
        async def main() -> dict[str, Any]:
            box, g = FakeBox(), governor(per_identity=600)
            counter = {"n": 0}

            def answer(identity: str, cls: CallClass, now: float) -> Optional[BaseException]:
                counter["n"] += 1
                return Box503() if now < 120.0 and counter["n"] % 5 < 3 else None

            box.answer = answer
            out: dict[str, Any] = {}
            await steady(g, box, "u-1", CallClass.BULK, 15.0, workers=8)
            out["opened"] = g.snapshot()["lanes"]["u-1"]["breaker"]
            before = len(box.calls)
            refused = await call_many(g, box, "u-1", CallClass.BULK, 20)
            out["refused"] = sum(isinstance(r, BreakerOpen) for r in refused)
            out["sent_while_open"] = len(box.calls) - before
            start = asyncio.get_running_loop().time()
            box.answer = lambda i, c, t: None
            await steady(g, box, "u-1", CallClass.INCREMENTAL, start + 20.0, workers=8)
            out["incremental_while_open"] = len([t for t in box.times("u-1", CallClass.INCREMENTAL) if start <= t < start + 20.0])
            await asyncio.sleep(60.0)
            probes = await call_many(g, box, "u-1", CallClass.BULK, 20)
            out["probes_ok"] = sum(r == "ok" for r in probes)
            out["after"] = g.snapshot()["lanes"]["u-1"]["breaker"]
            out["after_ok"] = sum(r == "ok" for r in await call_many(g, box, "u-1", CallClass.BULK, 20))
            return out

        out = vrun(main())
        assert out["opened"] == "open"
        assert out["refused"] == 20 and out["sent_while_open"] == 0
        # A tenth of 600 a minute is 1 a second: about 20 in 20 s (plus the bucket's one-second burst).
        assert 10 <= out["incremental_while_open"] <= 25
        # Half-open: five probes go and the other bulk calls are still refused; they pass, and it closes.
        assert out["probes_ok"] == gov.BREAKER_PROBES
        assert out["after"] == "closed"
        assert out["after_ok"] == 20

    def test_a_failed_probe_opens_it_again(self) -> None:
        async def main() -> tuple[str, str]:
            box, g = FakeBox(), governor(per_identity=600)
            box.answer = lambda i, c, t: Box503()
            await steady(g, box, "u-1", CallClass.INCREMENTAL, 30.0, workers=8)
            first = g.snapshot()["lanes"]["u-1"]["breaker"]
            await asyncio.sleep(61.0)
            await call_many(g, box, "u-1", CallClass.INCREMENTAL, 1)
            return first, g.snapshot()["lanes"]["u-1"]["breaker"]

        assert vrun(main()) == ("open", "open")

    def test_429s_never_open_it(self) -> None:
        async def main() -> str:
            box, g = FakeBox(), governor(per_identity=600)
            box.answer = lambda i, c, t: Box429(1.0)
            await steady(g, box, "u-1", CallClass.BULK, 120.0, workers=8)
            return g.snapshot()["lanes"]["u-1"]["breaker"]

        assert vrun(main()) == "closed"

    def test_server_errors_back_off_1_4_16_then_hand_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gov, "BACKOFF_JITTER", 0.0)

        async def main() -> tuple[list[float], Any]:
            box, g = FakeBox(latency=0.0), governor()
            box.answer = lambda i, c, t: Box503()
            result = await call_many(g, box, "u-1", CallClass.BULK, 1)
            return box.times(), result[0]

        times, result = vrun(main())
        assert isinstance(result, Box503)
        assert [round(b - a, 6) for a, b in zip(times, times[1:])] == [1.0, 4.0, 16.0]


# ---- The cap never blocks narrowing work ------------------------------------------------------------------

class TestNarrowingClasses:
    def test_narrowing_classes(self) -> None:
        """At the bulk cap, BULK and BULK_INDEX are refused without a call to Box; INCREMENTAL (changes, removed
        access, the directory) and INTERACTIVE (previews) go on."""
        async def main() -> dict[str, Any]:
            box, g = FakeBox(), governor(cap=10)
            await call_many(g, box, "u-1", CallClass.BULK, 10)
            out: dict[str, Any] = {"allowed": g.bulk_allowed()}
            sent = len(box.calls)
            for cls in CallClass:
                result = (await call_many(g, box, "u-1", cls, 1))[0]
                out[cls] = type(result).__name__ if isinstance(result, BaseException) else result
            out["sent"] = len(box.calls) - sent
            return out

        out = vrun(main())
        assert out["allowed"] is False
        assert out[CallClass.BULK] == out[CallClass.BULK_INDEX] == BudgetExhausted.__name__
        assert out[CallClass.INCREMENTAL] == out[CallClass.INTERACTIVE] == "ok"
        assert out["sent"] == 2

    def test_the_caller_s_class_comes_from_its_context(self) -> None:
        async def main() -> list[CallClass]:
            box, g = FakeBox(), governor(default_class=CallClass.INCREMENTAL)
            await g.run("u-1", None, box.fn("u-1", CallClass.INCREMENTAL))
            with call_class(CallClass.BULK):
                await g.run("u-1", None, box.fn("u-1", CallClass.BULK))
                await asyncio.gather(g.run("u-1", None, box.fn("u-1", CallClass.BULK)))
            return list(g.snapshot()["by_class"])

        assert sorted(vrun(main())) == sorted([CallClass.INCREMENTAL.value, CallClass.BULK.value])


# ---- the ledger --------------------------------------------------------------------------------------------------

class MemoryConfig:
    """The config service's calls the ledger makes, on a dict."""

    def __init__(self) -> None:
        self.values: dict[str, Any] = {}
        self.fail = False

    async def set_config(self, key: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        if self.fail:
            return False
        self.values[key] = value
        return True

    async def get_config(self, key: str, default: Any = None, **_: Any) -> Any:  # noqa: ANN401
        if self.fail:
            raise RuntimeError("store down")
        return self.values.get(key, default)

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        if self.fail:
            raise RuntimeError("store down")
        return [k for k in self.values if k.startswith(directory)]

    async def create_config_if_absent(self, key: str, value: Any, **_: Any) -> bool:  # noqa: ANN401
        if key in self.values:
            return False
        self.values[key] = value
        return True

    async def delete_config(self, key: str, **_: object) -> bool:
        return self.values.pop(key, None) is not None


bridge_cas_class(MemoryConfig)


class TestBudgetKeys:
    def test_budget_keys_per_process(self) -> None:
        """Four workers in one container, 12,000 bulk calls each, are counted as 48,000, and the 40,000 cap
        trips in every one of them. Each writes only its own key under the month."""
        async def main() -> tuple[list[int], list[bool], list[str]]:
            config = MemoryConfig()
            governors = [governor(cap=40_000, ledger=BudgetLedger(config, "c-1", f"host-1-sync-exec-0-p{pid}"))
                         for pid in (101, 102, 103, 104)]
            for g in governors:
                for _ in range(12_000):
                    g._month.count(CallClass.BULK, "folders_get_folder_items", "ok", "u-1")
                await g.flush()
            for g in governors:
                await g.refresh()
            return [g.bulk_used() for g in governors], [g.bulk_allowed() for g in governors], sorted(config.values)

        used, allowed, keys = vrun(main())
        assert used == [48_000] * 4 and allowed == [False] * 4
        assert keys == [f"/services/connectors/c-1/box/budget/2026-11/host-1-sync-exec-0-p{pid}" for pid in (101, 102, 103, 104)]

    def test_the_others_are_read_again_at_most_once_a_minute(self) -> None:
        async def main() -> list[int]:
            config = MemoryConfig()
            other = governor(ledger=BudgetLedger(config, "c-1", "p-other"))
            mine = governor(cap=1_000, ledger=BudgetLedger(config, "c-1", "p-mine"))
            box = FakeBox(latency=0.0)
            seen = []
            await mine.run("u-1", CallClass.BULK, box.fn("u-1", CallClass.BULK))
            for _ in range(500):
                other._month.count(CallClass.BULK, "r", "ok", "u-1")
            await other.flush()
            await mine.run("u-1", CallClass.BULK, box.fn("u-1", CallClass.BULK))
            seen.append(mine.bulk_used())
            await asyncio.sleep(61.0)
            await mine.run("u-1", CallClass.BULK, box.fn("u-1", CallClass.BULK))
            seen.append(mine.bulk_used())
            return seen

        assert vrun(main()) == [2, 503]

    def test_a_new_month_starts_from_nothing(self) -> None:
        async def main() -> tuple[int, int, list[str]]:
            config = MemoryConfig()
            clock = LoopClock(start=datetime(2026, 11, 30, 23, 59, 0, tzinfo=timezone.utc))
            g = governor(cap=100, clock=clock, ledger=BudgetLedger(config, "c-1", "p-1"))
            box = FakeBox(latency=0.0)
            await call_many(g, box, "u-1", CallClass.BULK, 30)
            before = g.bulk_used()
            await asyncio.sleep(120.0)
            await call_many(g, box, "u-1", CallClass.BULK, 5)
            await g.flush()
            return before, g.bulk_used(), sorted(config.values)

        before, after, keys = vrun(main())
        assert (before, after) == (30, 5)
        assert keys == ["/services/connectors/c-1/box/budget/2026-11/p-1", "/services/connectors/c-1/box/budget/2026-12/p-1"]

    def test_a_store_that_cannot_be_read_keeps_the_last_totals(self) -> None:
        async def main() -> tuple[int, int]:
            config = MemoryConfig()
            other, mine = (governor(ledger=BudgetLedger(config, "c-1", p)) for p in ("p-2", "p-1"))
            for _ in range(40):
                other._month.count(CallClass.BULK, "r", "ok", "u-1")
            await other.flush()
            await mine.refresh()
            first = mine.bulk_used()
            config.fail = True
            await mine.refresh()
            return first, mine.bulk_used()

        assert vrun(main()) == (40, 40)

    def test_token_requests_are_counted_in_their_caller_s_class(self) -> None:
        async def main() -> dict[str, Any]:
            g = governor()
            with call_class(CallClass.BULK):
                g.count_token_request()
            g.count_token_request()
            return g.snapshot()

        snap = vrun(main())
        assert snap["token_requests"] == 2 and snap["bulk"] == 1 and snap["calls"] == 2


class TestNotices:
    def test_each_notice_once_a_month_whichever_process_sees_it(self) -> None:
        async def main() -> list[tuple[str, int]]:
            config = MemoryConfig()
            sent: list[tuple[str, int]] = []

            async def notify(kind: str, level: int, used: int, limit: int) -> None:
                sent.append((kind, level))

            gs = [governor(cap=100, total_notice=200, notify=notify, ledger=BudgetLedger(config, "c-1", p))
                  for p in ("p-1", "p-2")]
            box = FakeBox(latency=0.0)
            for _ in range(6):
                for g in gs:
                    await call_many(g, box, "u-1", CallClass.BULK, 20)
                    await asyncio.sleep(61.0)
                    await g.flush()
            for g in gs:
                await call_many(g, box, "u-1", CallClass.INCREMENTAL, 100)
                await g.flush()
            for g in gs:
                await g.refresh()
            return sent

        sent = vrun(main())
        assert sorted(sent) == sorted([("bulk", 80), ("bulk", 100), ("total", 80), ("total", 100)])


class TestPressureNotices:
    """Box throttling or failing the sync is told once, then at most once an hour; a preview never tells it."""

    @staticmethod
    def told(scenario: Callable[[RateGovernor, FakeBox], Coroutine[Any, Any, None]]) -> list[str]:
        sent: list[str] = []

        async def notify(kind: str, level: int, used: int, limit: int) -> None:
            sent.append(kind)

        async def main() -> None:
            box, g = FakeBox(), governor(notify=notify)
            await scenario(g, box)
            await g.flush()

        vrun(main())
        return sent

    def test_a_background_call_throttled_until_it_gives_up_is_told_once(self) -> None:
        async def scenario(g: RateGovernor, box: FakeBox) -> None:
            box.answer = lambda i, c, t: Box429(3.0)
            await call_many(g, box, "u-1", CallClass.BULK, 3)

        assert self.told(scenario) == ["throttled"]

    def test_a_pause_of_everyone_that_the_calls_outwait_tells_nothing(self) -> None:
        async def scenario(g: RateGovernor, box: FakeBox) -> None:
            box.answer = lambda i, c, t: Box429(1.0) if t < 1.0 else None
            results = await asyncio.gather(*(call_many(g, box, i, CallClass.INCREMENTAL, 1) for i in ("u-1", "u-2", "u-3")))
            # Every identity was paused, and each call then went through: nothing was lost, so nothing is told.
            assert [r for rs in results for r in rs] == ["ok", "ok", "ok"]
            assert g.snapshot()["global_paused_until"] > 0

        assert self.told(scenario) == []

    def test_a_breaker_that_opens_is_told(self) -> None:
        async def scenario(g: RateGovernor, box: FakeBox) -> None:
            box.answer = lambda i, c, t: Box503()
            await steady(g, box, "u-2", CallClass.BULK, asyncio.get_running_loop().time() + 15.0, workers=8)

        assert self.told(scenario) == ["failing"]

    def test_a_preview_that_is_throttled_tells_nothing(self) -> None:
        async def scenario(g: RateGovernor, box: FakeBox) -> None:
            # Every try throttled, on three identities at once: a pause of everyone, and calls that run out of tries.
            box.answer = lambda i, c, t: Box429(1.0)
            results = await asyncio.gather(*(call_many(g, box, i, CallClass.INTERACTIVE, 1) for i in ("u-1", "u-2", "u-3")))
            assert all(isinstance(r, Box429) for rs in results for r in rs)
            assert g.snapshot()["global_paused_until"] > 0

        assert self.told(scenario) == []

    def test_pressure_inside_the_hour_of_a_notice_is_dropped_not_queued(self) -> None:
        async def scenario(g: RateGovernor, box: FakeBox) -> None:
            box.answer = lambda i, c, t: Box429(3.0)
            await call_many(g, box, "u-1", CallClass.BULK, 1)
            await g.flush()
            box.answer = lambda i, c, t: Box503()
            await steady(g, box, "u-2", CallClass.BULK, asyncio.get_running_loop().time() + 15.0, workers=8)
            await g.flush()
            await asyncio.sleep(gov.PRESSURE_NOTICE_EVERY + 1)
            box.answer = lambda i, c, t: None
            await call_many(g, box, "u-1", CallClass.BULK, 1)
            await g.flush()
            box.answer = lambda i, c, t: Box429(3.0)
            await call_many(g, box, "u-3", CallClass.BULK, 1)

        # The breaker that opened inside the hour is not told later either; pressure after the hour is.
        assert self.told(scenario) == ["throttled", "throttled"]

    def test_a_notice_that_fails_to_send_never_breaks_calls(self) -> None:
        calls: list[str] = []

        async def notify(kind: str, level: int, used: int, limit: int) -> None:
            calls.append(kind)
            raise RuntimeError("broker down")

        async def main() -> list[Any]:
            box, g = FakeBox(), governor(notify=notify)
            box.answer = lambda i, c, t: Box429(3.0)
            await call_many(g, box, "u-1", CallClass.BULK, 1)
            await g.flush()
            box.answer = lambda i, c, t: None
            return await call_many(g, box, "u-1", CallClass.BULK, 2)

        assert vrun(main()) == ["ok", "ok"]
        assert calls == ["throttled"]

    def test_two_connectors_each_tell_their_own(self) -> None:
        sent: list[tuple[str, str]] = []

        def notifier(name: str) -> Callable[[str, int, int, int], Coroutine[Any, Any, None]]:
            async def notify(kind: str, level: int, used: int, limit: int) -> None:
                sent.append((name, kind))
            return notify

        async def main() -> None:
            box = FakeBox()
            box.answer = lambda i, c, t: Box429(3.0)
            a, b = governor(notify=notifier("a")), governor(notify=notifier("b"))
            await call_many(a, box, "u-1", CallClass.BULK, 1)
            await call_many(b, box, "u-1", CallClass.BULK, 1)
            await a.flush()
            await b.flush()

        vrun(main())
        assert sorted(sent) == [("a", "throttled"), ("b", "throttled")]


class TestCountingCalls:
    """A walk is charged with its own calls: those made inside ``counting_calls`` and in tasks started there, not those
    other work of the same process makes meanwhile."""

    def test_only_the_calls_made_inside_and_in_its_tasks_count(self) -> None:
        async def main() -> tuple[int, int]:
            box, g = FakeBox(), governor()
            other_work = asyncio.Event()

            async def content_fetches() -> None:
                # Started before the walk, in its own context, as a request's work is: it runs during the walk.
                await other_work.wait()
                await call_many(g, box, "u-2", CallClass.INTERACTIVE, 4)

            fetches = asyncio.create_task(content_fetches())
            with gov.counting_calls() as counted:
                await call_many(g, box, "u-1", CallClass.BULK, 2)
                other_work.set()
                await asyncio.gather(fetches, asyncio.create_task(call_many(g, box, "u-1", CallClass.BULK, 3)))
            await call_many(g, box, "u-1", CallClass.BULK, 1)
            return counted.calls, g.calls_made

        assert vrun(main()) == (5, 10)

    def test_each_try_of_a_retried_call_counts(self) -> None:
        async def main() -> tuple[int, int]:
            box, g = FakeBox(), governor()
            answers = iter([Box503(), Box503(), None])
            box.answer = lambda *_: next(answers)
            with gov.counting_calls() as counted:
                await g.run("u-1", CallClass.BULK, box.fn("u-1", CallClass.BULK))
            return counted.calls, len(box.calls)

        assert vrun(main()) == (3, 3)

    def test_a_call_run_in_a_thread_counts_once(self) -> None:
        """As a Box SDK call is: in an executor, in a copy of the caller's context."""
        async def main() -> int:
            g, loop = governor(), asyncio.get_running_loop()

            async def in_a_thread() -> str:
                return await loop.run_in_executor(None, contextvars.copy_context().run, lambda: "ok")

            with gov.counting_calls() as counted:
                for _ in range(4):
                    await g.run("u-1", CallClass.BULK, in_a_thread)
            return counted.calls

        assert vrun(main()) == 4

# ---- shares -----------------------------------------------------------------------------------------------

class TestShares:
    def test_in_process_rate_share(self) -> None:
        """Syncs in this process (the default) give it the whole rate, split among the connector
        workers. Executors of their own take 70 %, and the processes serving content split 30 %."""
        assert process_share(external_sync=False, runs_syncs=True, workers=1) == 1.0
        assert process_share(external_sync=False, runs_syncs=False, workers=1) == 1.0
        assert process_share(external_sync=False, runs_syncs=True, workers=4) == 0.25
        assert process_share(external_sync=True, runs_syncs=True, workers=4) == 0.7
        assert process_share(external_sync=True, runs_syncs=False, workers=2) == pytest.approx(0.15)

        async def main() -> tuple[float, float]:
            g = governor(per_identity=600, share=1.0)
            whole = g.per_identity_rate
            g.set_share(0.25)
            return whole, g.per_identity_rate

        assert vrun(main()) == (600.0, 150.0)

    def test_a_share_holds_in_every_window(self) -> None:
        async def main() -> FakeBox:
            box, g = FakeBox(), governor(per_identity=600, share=0.3)
            await steady(g, box, "u-1", CallClass.BULK, 150.0)
            return box

        assert max_in_window(vrun(main()).times("u-1")) <= 180


# ---- settings ----------------------------------------------------------------------------------------------------

class TestSettings:
    def test_there_is_no_cap_or_notice_by_default(self) -> None:
        settings = GovernorSettings.from_sync_config(None)
        assert settings == GovernorSettings()
        assert settings.monthly_bulk_call_cap is None and settings.monthly_total_call_notice is None
        assert settings.per_identity_rate_per_min == 600

    @pytest.mark.parametrize("sync", [
        {"monthlyBulkCallCap": "90000"}, {"values": {"monthlyBulkCallCap": 90000}},
        {"customValues": {"monthlyBulkCallCap": "90000"}},
    ])
    def test_an_admin_raises_the_cap(self, sync: dict[str, Any]) -> None:
        assert GovernorSettings.from_sync_config(sync).monthly_bulk_call_cap == 90_000

    @pytest.mark.parametrize("value", ["", "0", "-5", "abc", "nan", "1e12", None])
    def test_a_value_that_is_no_cap_keeps_the_default(self, value: Any) -> None:  # noqa: ANN401
        assert GovernorSettings.from_sync_config({"monthlyBulkCallCap": value}).monthly_bulk_call_cap is None

    def test_rates_out_of_range_keep_their_defaults(self) -> None:
        settings = GovernorSettings.from_sync_config({"perIdentityRatePerMin": "5000", "maxConcurrency": "0"})
        assert (settings.per_identity_rate_per_min, settings.max_concurrency) == (600, 8)


# ---- A storm wakes the bucket's burst, not every waiter ---------------------------------------------------

class TestStormWakes:
    def test_a_storm_s_end_wakes_no_more_than_the_burst(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """200 calls wait on one identity through a 60 s storm (Retry-After 30). In no second do more waiters resume
        than the bucket's one-second burst, plus the one head that sleeps on the timer."""
        resumes: dict[int, int] = defaultdict(int)
        real_sleep = gov._sleep
        real_resolve = gov._resolve

        async def counted_sleep(clock: Any, seconds: float, why: str) -> None:  # noqa: ANN401
            await real_sleep(clock, seconds, why)
            resumes[int(asyncio.get_running_loop().time())] += 1

        def counted_resolve(future: Any) -> None:  # noqa: ANN401
            if not future.done():
                resumes[int(asyncio.get_running_loop().time())] += 1
            real_resolve(future)

        monkeypatch.setattr(gov, "_sleep", counted_sleep)
        monkeypatch.setattr(gov, "_resolve", counted_resolve)

        async def main() -> tuple[FakeBox, float]:
            box, g = FakeBox(), governor(per_identity=600, max_concurrency=8)
            box.answer = lambda i, c, t: Box429(30.0) if 1.0 <= t < 61.0 else None
            loop = asyncio.get_running_loop()
            await asyncio.sleep(1.0)
            await call_many(g, box, "u-1", CallClass.BULK, 200)
            return box, loop.time()

        box, _ = vrun(main())
        burst = 600 / 60
        assert max(resumes.values()) <= burst + 2, max(resumes.items(), key=lambda kv: kv[1])
        assert len([t for t in box.times() if t >= 61.0]) >= 190


class TestWakeups:
    @pytest.mark.timeout(60, method="thread")
    def test_a_waiter_that_changes_the_next_in_line_wakes_it(self) -> None:
        """Previews keep arriving, 40 at a time through four preview slots, while a walk calls one at a time as the same
        identity. Each arrival can make another waiter the next in line; that one must be woken, or the identity stalls
        until the next arrival, and for good once arrivals stop (on this loop, a hang)."""
        async def main() -> tuple[int, int, float]:
            box, g = FakeBox(latency=0.05), governor(per_identity=600)
            loop = asyncio.get_running_loop()
            gate = asyncio.Semaphore(40)

            async def preview() -> None:
                async with gate:
                    await g.run("u-1", CallClass.INTERACTIVE, box.fn("u-1", CallClass.INTERACTIVE))

            async def walk() -> None:
                for _ in range(300):
                    await g.run("u-1", CallClass.BULK, box.fn("u-1", CallClass.BULK))

            walking = asyncio.create_task(walk())
            # Another identity busy all along: time moves on while u-1's waiters wait, so which of them goes next
            # changes by time alone.
            other = asyncio.create_task(steady(g, box, "u-2", CallClass.BULK, 200.0, workers=4))
            previews = []
            for _ in range(400):
                previews.append(asyncio.create_task(preview()))
                await asyncio.sleep(0.001)
            await asyncio.gather(walking, *previews)
            took = loop.time()
            await other
            return len(box.times("u-1", CallClass.BULK)), len(box.times("u-1", CallClass.INTERACTIVE)), took

        bulk, interactive, took = vrun(main())
        assert (bulk, interactive) == (300, 400)
        # 400 previews at a fifth of 600 a minute take about 200 s; the walk shares the rest.
        assert took < 260

    def test_time_alone_changing_the_next_in_line_still_wakes_it(self) -> None:
        """The interleaving that stalled a walk among previews: a preview waits because the identity's preview share
        is spent, so the walk's call is next. Time passes before the walk's call runs (a busy loop, another identity's
        work), the share refills, and the preview is next again. The walk's call finds it is not next and waits; it
        must wake the preview, or both wait for a wake that never comes."""
        class ManualClock(LoopClock):
            def __init__(self) -> None:
                super().__init__()
                self.now = 0.0

            def monotonic(self) -> float:
                return self.now

        async def main() -> bool:
            clock = ManualClock()
            g = governor(per_identity=600, clock=clock)
            loop = asyncio.get_running_loop()
            lane = g._lane("u-1")
            lane.interactive.tokens = 0.0
            preview, walk = gov._Waiter(CallClass.INTERACTIVE, loop, 0.0), gov._Waiter(CallClass.BULK, loop, 0.0)
            for waiter in (preview, walk):
                lane.queues[waiter.cls].append(waiter)
            with g._lock:
                assert g._try_admit(lane, preview, clock.now) is gov._SIGNAL
            clock.now = 1.0
            with g._lock:
                assert g._try_admit(lane, walk, clock.now) is gov._SIGNAL
            await asyncio.sleep(0)
            return preview.future is not None and preview.future.done()

        assert vrun(main()) is True


def test_the_sync_form_shows_only_the_batch_size() -> None:
    """Like the other file connectors, Box shows no rate or budget settings: the defaults hold."""
    from app.connectors.sources.box.connector import BoxConnector

    fields = BoxConnector._connector_metadata["config"]["sync"]["customFields"]
    assert [f["name"] for f in fields] == ["batchSize"]


def test_the_folder_and_owner_filters_start_unset() -> None:
    """A list filter with a default operator shows as set in the UI even when empty, so these carry none."""
    from app.connectors.sources.box.connector import BoxConnector

    sync = BoxConnector._connector_metadata["config"]["filters"]["sync"]["schema"]["fields"]
    by_name = {f["name"]: f for f in sync}
    for name in ("folder_ids", "owner_ids"):
        assert not by_name[name].get("defaultOperator"), name
