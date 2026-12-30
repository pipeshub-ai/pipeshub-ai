"""``EmbedWindow.snapshot()``: read-only figures that nothing resets."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from app.services.llm_gateway.embed_window import ZERO_WAIT_S, EmbedWindow
from app.services.llm_gateway.rate_bucket import Cost, RateLimits

if TYPE_CHECKING:
    from collections.abc import Callable


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _window(clock: Clock, limits: RateLimits | None) -> EmbedWindow:
    return EmbedWindow(clock=clock, limits=(lambda: limits) if limits is not None else None)


def _run_seconds(w: EmbedWindow, clock: Clock, seconds: int, *, requests: int, tokens: int, per_second: int = 1) -> None:
    for _ in range(seconds):
        for _ in range(per_second):
            w.note_admitted(0.0, Cost(requests, tokens))
        clock.now += 1.0
        w.tick()


def test_share_is_the_larger_of_the_token_and_the_request_share() -> None:
    clock = Clock()
    # 600 requests a minute allow 10 a second (8.5 at the target share); 1,000,000 tokens a minute allow 16,666 a second.
    w = _window(clock, RateLimits(rpm=600, tpm=1_000_000))
    _run_seconds(w, clock, 60, requests=1, tokens=100, per_second=8)  # 8 req/s (~94 % of 8.5) but only 800 tok/s (~6 %)
    h = w.snapshot()
    assert h.rpm_share is not None and h.tpm_share is not None
    assert h.rpm_share > 0.5 > h.tpm_share
    assert h.share == max(h.rpm_share, h.tpm_share)


def test_an_rpm_only_key_has_a_share_and_the_used_share_is_the_same_figure() -> None:
    clock = Clock()
    w = _window(clock, RateLimits(rpm=600))
    _run_seconds(w, clock, 60, requests=1, tokens=100, per_second=8)
    h = w.snapshot()
    assert h.tpm_share is None and h.rpm_share is not None and h.share == h.rpm_share and h.share > 0.5
    assert w.used_share() == h.rpm_share  # the figure counts a request limit alone, as it does on main


def test_no_limit_means_no_share() -> None:
    clock = Clock()
    for limits in (None, RateLimits()):
        w = _window(clock, limits)
        _run_seconds(w, clock, 10, requests=1, tokens=100)
        assert w.snapshot().share is None


def test_accumulators_are_cumulative_and_not_cleared_by_the_recompute() -> None:
    clock = Clock()
    w = _window(clock, RateLimits(tpm=100_000))
    w.note_byte_wait(0.5)
    w.note_byte_wait(0.25)
    w.note_admitted(2.0, Cost(1, 10), bucket_wait_s=1.0)
    w.note_admitted(0.0, Cost(1, 10), bucket_wait_s=0.0)
    first = w.snapshot()
    assert w.snapshot() == first  # a second reader sees the same
    clock.now += 5.0
    w.tick()  # the once-a-second recompute clears its own per-interval lists
    assert w.snapshot().admissions == 2 and w.snapshot().byte_wait_s == pytest.approx(0.75) and w.snapshot().byte_waits == 2
    assert w._waits == []  # the existing drained list is still drained


async def test_slot_wait_and_bucket_wait_are_reported_separately_and_byte_wait_is_in_wait_s() -> None:
    clock = Clock()
    w = _window(clock, RateLimits(tpm=100_000))
    with w.record() as gate:
        async with w.slot(gate) as first:
            first.admitted()
            second_started = asyncio.ensure_future(_take(w, gate, clock))
            await _queued(lambda: gate.sem.waiting + w._sem.waiting == 1)
            clock.now += 3.0  # the second batch has been waiting for a slot for three seconds
        await second_started
    with w.bucket_wait():
        clock.now += 2.0
    w.note_byte_wait(0.5)
    h = w.snapshot()
    assert h.slot_wait_s == pytest.approx(3.0) and h.slot_waits == 2
    assert h.bucket_wait_s == pytest.approx(2.0) and h.bucket_waits == 1
    assert h.byte_wait_s == pytest.approx(0.5)
    assert h.wait_s == pytest.approx(5.5)


async def _queued(condition: Callable[[], bool]) -> None:
    """Yield to the loop until ``condition`` holds: the other task has reached its wait, whatever the machine's speed."""
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("the batch never queued")


async def _take(w: EmbedWindow, gate: object, clock: Clock) -> None:
    async with w.slot(gate) as s:  # type: ignore[arg-type]
        s.admitted()


def test_waiting_batches_counts_the_batches_at_the_bucket_now() -> None:
    clock = Clock()
    w = _window(clock, RateLimits(tpm=100_000))
    a, b = w.bucket_wait(), w.bucket_wait()
    a.__enter__()
    b.__enter__()
    assert w.snapshot().waiting_batches == 2
    b.__exit__(None, None, None)
    assert w.snapshot().waiting_batches == 1
    a.__exit__(None, None, None)
    assert w.snapshot().waiting_batches == 0


def test_a_failed_wait_still_leaves_the_queue() -> None:
    w = _window(Clock(), RateLimits(tpm=1))
    with pytest.raises(RuntimeError), w.bucket_wait():
        raise RuntimeError
    assert w.snapshot().waiting_batches == 0


def test_zero_wait_admissions_count_the_bucket_wait_only() -> None:
    clock = Clock()
    w = _window(clock, RateLimits(tpm=100_000))
    w.note_admitted(30.0, Cost(1, 10), bucket_wait_s=0.0)  # a long wait for bytes, none at the bucket: still a zero-wait admission
    w.note_admitted(0.0, Cost(1, 10), bucket_wait_s=ZERO_WAIT_S * 2)  # waited at the bucket
    w.note_admitted(0.0, Cost(1, 10))  # caller did not measure the bucket: the whole wait is used
    h = w.snapshot()
    assert h.admissions == 3 and h.zero_wait_admissions == 2


def test_existing_decisions_are_unchanged_by_reading() -> None:
    """The window's size and its bound_by after the same admissions are the same with and without readers."""

    def run(read: bool) -> tuple[int, str, float | None]:
        clock = Clock()
        w = _window(clock, RateLimits(tpm=200_000))
        for _ in range(90):
            w.note_admitted(0.0, Cost(1, 1500), bucket_wait_s=0.0)
            if read:
                w.snapshot()
            clock.now += 1.0
            w.tick()
        return w.window, w.bound_by, w.used_share()

    assert run(True) == run(False)


def test_the_request_share_comes_from_requests_and_not_from_tokens() -> None:
    """100 tokens a request at 8 requests a second: tokens a second is 100 times the request rate, so a share taken from tokens would read
    about 94 (and clip nothing). The request share of 600 a minute is 8 / 8.5."""
    clock = Clock()
    w = _window(clock, RateLimits(rpm=600))
    _run_seconds(w, clock, 60, requests=1, tokens=100, per_second=8)
    assert w.snapshot().rpm_share == pytest.approx(8 / 8.5, rel=0.05)


def test_the_token_share_comes_from_tokens_and_not_from_requests() -> None:
    clock = Clock()
    w = _window(clock, RateLimits(tpm=60_000))  # 1,000 tokens a second, 850 at the target share
    _run_seconds(w, clock, 60, requests=1, tokens=100, per_second=8)  # 800 tokens a second
    assert w.snapshot().tpm_share == pytest.approx(800 / 850, rel=0.05)


def test_a_limited_key_has_no_share_before_its_first_admission() -> None:
    clock = Clock()
    w = _window(clock, RateLimits(rpm=600, tpm=100_000))
    h = w.snapshot()
    assert h.share is None and h.tpm_share is None and h.rpm_share is None  # not 0.0: there is no rate to read yet
    w.note_admitted(0.0, Cost(1, 100))
    clock.now += 1.0
    w.tick()
    assert w.snapshot().share is not None


def test_the_shares_and_the_used_share_come_from_one_formula() -> None:
    clock = Clock()
    w = _window(clock, RateLimits(tpm=60_000, rpm=600))
    _run_seconds(w, clock, 60, requests=1, tokens=100, per_second=8)
    assert w.snapshot().tpm_share == w.used_share()
