"""The indexing cap grows only while calls wait and the provider serves all of them, and one refusal takes it back."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.llm_gateway.adaptive_limit import (
    HOLD_SECONDS,
    MAX_HOLD_SECONDS,
    ROUND_CALLS,
    STEP_SECONDS,
    AdaptiveLimit,
)
from app.services.llm_gateway.gateway import LLMGateway
from app.services.llm_gateway.limiter import CallSlots
from tests.support.provider_errors import openai_error


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Limiter(CallSlots):
    """A semaphore whose queue the test sets."""

    queue = 5

    @property
    def waiting(self) -> int:
        return self.queue


def _adaptive(floor: int = 4, ceiling: int = 12) -> tuple[AdaptiveLimit, _Limiter, _Clock]:
    limiter, clock = _Limiter(floor), _Clock()
    return AdaptiveLimit(limiter, ceiling=ceiling, clock=clock), limiter, clock


def _serve(adaptive: AdaptiveLimit, clock: _Clock, calls: int, seconds: float = 4.0) -> None:
    for _ in range(calls):
        clock.now += 1.0
        adaptive.served(seconds)


def test_it_grows_to_the_ceiling_while_calls_wait_and_are_served() -> None:
    adaptive, limiter, clock = _adaptive()
    _serve(adaptive, clock, ROUND_CALLS - 1)
    assert limiter.limit == 4  # too little is known about a call's time
    _serve(adaptive, clock, 8 * ROUND_CALLS)
    assert limiter.limit == 12


def test_a_step_needs_a_full_round_of_answers_and_time() -> None:
    adaptive, limiter, clock = _adaptive()
    _serve(adaptive, clock, ROUND_CALLS)
    grown = limiter.limit
    for _ in range(50):
        adaptive.served(4.0)
    assert limiter.limit == grown == 5  # no time passed
    clock.now += STEP_SECONDS
    adaptive.served(4.0)
    assert limiter.limit == 6


def test_it_stays_when_nothing_waits() -> None:
    adaptive, limiter, clock = _adaptive()
    limiter.queue = 0
    _serve(adaptive, clock, 200)
    assert limiter.limit == 4


def test_a_refusal_takes_it_back_at_once_and_holds_it() -> None:
    adaptive, limiter, clock = _adaptive()
    _serve(adaptive, clock, 200)
    adaptive.refused()
    assert limiter.limit == 4
    _serve(adaptive, clock, int(HOLD_SECONDS) - 1)
    assert limiter.limit == 4
    _serve(adaptive, clock, 100)
    assert limiter.limit > 4


def test_refusals_of_one_incident_are_one_hold_and_returning_ones_double_it() -> None:
    adaptive, limiter, clock = _adaptive()
    for expected in (HOLD_SECONDS, 2 * HOLD_SECONDS, 4 * HOLD_SECONDS):
        adaptive.refused()
        adaptive.refused()  # sent before the cap came down
        _serve(adaptive, clock, int(expected) - 1)
        assert limiter.limit == 4
        clock.now += 1.0
        _serve(adaptive, clock, 20)
        assert limiter.limit > 4
    for _ in range(10):
        adaptive.refused()
        clock.now += MAX_HOLD_SECONDS
    _serve(adaptive, clock, 100)
    assert limiter.limit > 4  # never held longer than the most


def test_a_calm_stretch_forgets_the_doubling() -> None:
    adaptive, limiter, clock = _adaptive()
    adaptive.refused()
    clock.now += HOLD_SECONDS
    adaptive.refused()
    clock.now += 10 * HOLD_SECONDS
    adaptive.refused()
    _serve(adaptive, clock, int(HOLD_SECONDS) + 60)
    assert limiter.limit > 4


def test_a_model_that_only_queues_the_calls_takes_it_back() -> None:
    """A model server with few slots never refuses: every answer just takes longer the more calls are sent."""
    adaptive, limiter, clock = _adaptive()
    seen = []
    for _ in range(3000):
        clock.now += 1.0
        adaptive.served(float(limiter.limit))
        seen.append(limiter.limit)
    assert max(seen) == 6  # 1.25 times the start's four, and one call more
    assert sum(seen) / len(seen) < 4.15


def test_one_slow_round_is_chance() -> None:
    adaptive, limiter, clock = _adaptive()
    _serve(adaptive, clock, 3 * ROUND_CALLS)
    grown = limiter.limit
    _serve(adaptive, clock, ROUND_CALLS, seconds=9.0)
    assert limiter.limit == grown > 4
    _serve(adaptive, clock, ROUND_CALLS)
    assert limiter.limit == grown + 1


@pytest.mark.asyncio
async def test_the_jobs_follow_the_calls_and_their_queue_counts() -> None:
    adaptive, limiter, clock = _adaptive()
    limiter.queue = 0  # no more jobs than calls: only jobs wait
    waiting = [asyncio.create_task(limiter.jobs.acquire()) for _ in range(20)]
    await asyncio.sleep(0)
    assert limiter.jobs.waiting == 16
    _serve(adaptive, clock, 8 * ROUND_CALLS)
    assert limiter.limit == limiter.jobs.limit == 12
    adaptive.refused()
    assert limiter.limit == limiter.jobs.limit == 4
    for task in waiting:
        task.cancel()
    await asyncio.gather(*waiting, return_exceptions=True)


class _Model:
    def __init__(self, room: int | None = None) -> None:
        self.room, self.running, self.peak = room, 0, 0

    async def ainvoke(self, _messages: Any) -> Any:  # noqa: ANN401
        self.running += 1
        self.peak = max(self.peak, self.running)
        try:
            await asyncio.sleep(0.002)
            if self.room is not None and self.running > self.room:
                raise openai_error(429)
            return SimpleNamespace(content="ok", usage_metadata=None)
        finally:
            self.running -= 1


@pytest.mark.asyncio
async def test_the_gateway_grows_its_cap_only_with_a_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.llm_gateway.adaptive_limit.STEP_SECONDS", 0.0)
    for ceiling, peak in ((None, 4), (4, 4), (12, 12)):
        gateway, model = LLMGateway(4, ceiling=ceiling), _Model()
        await asyncio.gather(*(gateway.invoke(model, [], provider="p") for _ in range(300)))
        assert model.peak == peak
        assert gateway.slot_stats()["slots_max"] == peak


@pytest.mark.asyncio
async def test_a_429_takes_the_gateway_back_to_its_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.llm_gateway.adaptive_limit.STEP_SECONDS", 0.0)
    gateway, model = LLMGateway(4, ceiling=12), _Model(room=7)
    results = await asyncio.gather(*(gateway.invoke(model, [], provider="p") for _ in range(300)), return_exceptions=True)
    assert model.peak == 8  # one step past what the provider takes
    assert gateway.limiter.limit == 4
    assert sum(isinstance(r, BaseException) for r in results) <= 8


def test_a_question_takes_the_limit_back_at_once_and_it_grows_again_while_the_provider_has_room() -> None:
    adaptive, limiter, clock = _adaptive()
    _serve(adaptive, clock, 9 * ROUND_CALLS)
    adaptive.queries(True)
    assert limiter.limit == 4
    adaptive.queries(True)  # said again with every call: one step back, not one a call
    _serve(adaptive, clock, 18 * ROUND_CALLS)
    assert limiter.limit == 12


def test_while_people_ask_a_server_that_queues_is_noticed_at_the_first_step() -> None:
    adaptive, limiter, clock = _adaptive()
    adaptive.queries(True)
    highest = 0
    for _ in range(12 * ROUND_CALLS):  # a full server: each answer takes as long as there are calls in flight
        _serve(adaptive, clock, 1, seconds=float(limiter.limit))
        highest = max(highest, limiter.limit)
    assert highest == 5
    assert limiter.limit == 4


def test_a_quiet_minute_gives_the_limit_back_unless_the_provider_refused_meanwhile() -> None:
    adaptive, limiter, clock = _adaptive()
    _serve(adaptive, clock, 9 * ROUND_CALLS)
    adaptive.queries(True)
    adaptive.queries(False)
    assert limiter.limit == 12
    adaptive.queries(True)
    adaptive.refused()
    adaptive.queries(False)
    assert limiter.limit == 4


def test_a_round_with_more_long_calls_is_no_slower_server() -> None:
    adaptive, limiter, clock = _adaptive()
    for i in range(ROUND_CALLS):
        clock.now += 1
        adaptive.served(*((6.0, "classify") if i % 4 == 0 else (2.0, "table_summary")))
    assert limiter.limit == 5
    for _ in range(3 * ROUND_CALLS):
        clock.now += 1
        adaptive.served(6.0, "classify")
    assert limiter.limit == 8
