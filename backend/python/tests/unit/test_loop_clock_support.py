"""The test loop clocks (tests/support/loop_clock.py)."""

from __future__ import annotations

import asyncio

import pytest

from tests.support.loop_clock import holdable_loop_time

pytestmark = pytest.mark.asyncio


async def test_a_hold_moves_the_loop_clock_and_leaves_a_due_timer_overdue(monkeypatch: pytest.MonkeyPatch) -> None:
    hold = holdable_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    start = loop.time()
    fired: list[float] = []
    loop.call_later(1.0, lambda: fired.append(loop.time()))
    loop.call_later(0.5, hold, 5.0)
    await asyncio.sleep(2.0)
    # The timer due at 1.0 runs only once the 5 s hold is over, and no time passes waiting for it.
    assert fired == [pytest.approx(start + 5.5)]
    assert loop.time() == pytest.approx(start + 5.5)
