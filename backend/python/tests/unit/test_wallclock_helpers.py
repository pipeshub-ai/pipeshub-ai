"""WALLCLOCK-1's test helpers: ``thread_cpu`` reads this thread's work only, ``settle`` ends only a hang, ``on_virtual_time``
runs an async test on the loop's own clock."""

from __future__ import annotations

import asyncio
import gc
import threading
import time
from typing import TYPE_CHECKING

import pytest

from harness_core.testing.virtual_time import VirtualTimeLoop, on_virtual_time
from tests.support import settle as settle_module
from tests.support.cpu_budget import cost_problem, thread_cpu
from tests.support.eventually import until
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Callable


def test_thread_cpu_pauses_the_collector_for_the_block_and_restores_it() -> None:
    assert gc.isenabled()
    with thread_cpu():
        assert not gc.isenabled()
    assert gc.isenabled()


def test_thread_cpu_leaves_a_disabled_collector_disabled() -> None:
    gc.disable()
    try:
        with thread_cpu():
            pass
        assert not gc.isenabled()
    finally:
        gc.enable()


def test_thread_cpu_does_not_count_time_spent_off_the_cpu() -> None:
    blocked = threading.Event()
    with thread_cpu() as cpu:
        blocked.wait(0.2)
    assert cpu.seconds < 0.1


def test_thread_cpu_counts_the_work_of_its_thread() -> None:
    with thread_cpu() as cpu:
        total = sum(i * i for i in range(300_000))
    assert total > 0
    assert cpu.seconds > 0


@pytest.mark.parametrize(("steps", "linear"), [(lambda size: size * 100, True), (lambda size: size * size // 100, False)], ids=["linear", "quadratic"])
def test_cost_problem_over_the_budget_tells_linear_work_from_quadratic(steps: Callable[[int], int], linear: bool) -> None:
    def work(size: int) -> None:
        for _ in range(steps(size)):
            pass

    assert (cost_problem(work, 20_000, enough=0) is None) == linear


def test_cost_problem_within_the_budget_reads_the_work_once() -> None:
    sizes: list[int] = []
    assert cost_problem(sizes.append, 8, enough=10) is None
    assert sizes == [8]


async def test_settle_returns_what_finishes() -> None:
    async def answer() -> int:
        await asyncio.sleep(0)
        return 42

    assert await settle(answer()) == 42


async def test_settle_ends_a_hang_with_a_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settle_module, "SETTLE_S", 0.01)
    with pytest.raises(TimeoutError):
        await settle(asyncio.Event().wait())


async def test_until_ends_an_async_check_still_pending_at_its_timeout() -> None:
    never = asyncio.Event()

    async def check() -> bool:
        await never.wait()
        return True

    started = time.monotonic()
    assert await settle(until(check, timeout=0.2)) is False       # settle ends a hang: the check is bounded, not the test
    assert time.monotonic() - started >= 0.2


async def test_until_awaits_an_async_check_and_polls_a_sync_one() -> None:
    calls: list[int] = []

    async def check() -> bool:
        calls.append(1)
        return len(calls) >= 3

    assert await until(check) is True and len(calls) == 3
    assert await until(lambda: True) is True
    assert await until(lambda: False, timeout=0.05) is False


@on_virtual_time
async def test_on_virtual_time_runs_the_test_on_the_virtual_loop(tmp_path: object) -> None:
    loop = asyncio.get_running_loop()
    assert isinstance(loop, VirtualTimeLoop)
    started = loop.time()
    await asyncio.sleep(3600)
    assert loop.time() - started == 3600
    assert tmp_path is not None


@on_virtual_time
class TestOnVirtualTimeOnAClass:
    async def test_each_async_test_of_the_class_runs_on_it(self) -> None:
        assert isinstance(asyncio.get_running_loop(), VirtualTimeLoop)
