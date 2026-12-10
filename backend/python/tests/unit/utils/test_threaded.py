"""`to_thread_settled`: a cancelled caller waits for its thread, and the thread's outcome is always read,
so a failure after the cancel never logs "Task exception was never retrieved".

`to_thread_timed_from_start`: the timeout counts from when a thread starts the call, not from the submit.

Thread ordering uses `threading.Event`; no test depends on the clock.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import pytest

from app.utils.threaded import (
    settle_through_cancellation,
    to_thread_settled,
    to_thread_timed_from_start,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

_WAIT = 10


@pytest.fixture
async def loop_errors() -> AsyncIterator[list[str]]:
    """What the loop's exception handler reports, e.g. "Task exception was never retrieved"."""
    errors: list[str] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, ctx: errors.append(ctx["message"]))
    yield errors
    loop.set_exception_handler(None)


async def _collected() -> None:
    for _ in range(5):
        await asyncio.sleep(0)
    gc.collect()
    await asyncio.sleep(0)


async def _started(
    fn: Callable[[], None], started: threading.Event
) -> asyncio.Future[None]:
    caller = asyncio.ensure_future(to_thread_settled(fn))
    await asyncio.to_thread(started.wait, _WAIT)
    return caller


async def test_a_cancelled_caller_whose_thread_then_fails_leaves_nothing_unretrieved(
    loop_errors: list[str],
) -> None:
    started, go = threading.Event(), threading.Event()

    def sdk_call() -> None:
        started.set()
        go.wait(_WAIT)
        raise RuntimeError("throttled after the caller gave up")

    caller = await _started(sdk_call, started)
    caller.cancel()
    await asyncio.sleep(0)
    go.set()

    with pytest.raises(asyncio.CancelledError):
        await caller
    await _collected()

    assert loop_errors == []


async def test_a_cancelled_caller_is_handed_back_only_after_its_thread_ends() -> None:
    started, go, finished = threading.Event(), threading.Event(), threading.Event()

    def sdk_call() -> None:
        started.set()
        go.wait(_WAIT)
        finished.set()

    caller = await _started(sdk_call, started)
    caller.cancel()
    for _ in range(3):
        await asyncio.sleep(0)
    assert not caller.done()

    go.set()
    with pytest.raises(asyncio.CancelledError):
        await caller

    assert finished.is_set()


async def test_a_caller_cancelled_twice_is_still_handed_back_only_after_its_thread_ends() -> None:
    started, go, finished = threading.Event(), threading.Event(), threading.Event()

    def sdk_call() -> None:
        started.set()
        go.wait(_WAIT)
        finished.set()

    caller = await _started(sdk_call, started)
    caller.cancel()
    for _ in range(3):
        await asyncio.sleep(0)
    caller.cancel()  # a second cancellation while the caller already waits for the thread
    for _ in range(3):
        await asyncio.sleep(0)
    assert not caller.done(), "the second cancellation ended the wait while the thread still runs"

    go.set()
    with pytest.raises(asyncio.CancelledError):
        await caller

    assert finished.is_set()


async def test_settle_through_cancellation_returns_the_result_and_raises_the_failure_of_work_left_alone() -> None:
    async def answer() -> int:
        await asyncio.sleep(0)
        return 7

    async def fails() -> None:
        await asyncio.sleep(0)
        raise RuntimeError("the work failed")

    assert await settle_through_cancellation(asyncio.ensure_future(answer())) == 7
    with pytest.raises(RuntimeError, match="the work failed"):
        await settle_through_cancellation(asyncio.ensure_future(fails()))


async def test_a_thread_failure_reaches_a_caller_that_was_not_cancelled(
    loop_errors: list[str],
) -> None:
    def sdk_call() -> None:
        raise RuntimeError("throttled")

    with pytest.raises(RuntimeError, match="throttled"):
        await to_thread_settled(sdk_call)
    await _collected()

    assert loop_errors == []


async def test_the_thread_result_is_returned() -> None:
    assert await to_thread_settled(lambda: 42) == 42


async def test_a_thread_task_cancelled_at_shutdown_reports_nothing(
    loop_errors: list[str],
) -> None:
    started, go = threading.Event(), threading.Event()

    def sdk_call() -> None:
        started.set()
        go.wait(_WAIT)

    caller = await _started(sdk_call, started)
    (inner,) = [
        t for t in asyncio.all_tasks() if t.get_name() == "image_embedding_thread"
    ]
    inner.cancel()  # what asyncio.run does to every task at shutdown

    with pytest.raises(asyncio.CancelledError):
        await caller
    go.set()
    await _collected()

    assert loop_errors == []


async def test_a_twice_cancelled_caller_whose_thread_then_fails_leaves_nothing_unretrieved(
    loop_errors: list[str],
) -> None:
    started, go = threading.Event(), threading.Event()

    def sdk_call() -> None:
        started.set()
        go.wait(_WAIT)
        raise RuntimeError("throttled after the caller gave up")

    caller = await _started(sdk_call, started)
    (inner,) = [
        t for t in asyncio.all_tasks() if t.get_name() == "image_embedding_thread"
    ]
    caller.cancel()
    for _ in range(3):
        await asyncio.sleep(0)
    caller.cancel()  # a second cancel leaves the wait early (F61b)
    with pytest.raises(asyncio.CancelledError):
        await caller
    go.set()
    await asyncio.wait({inner})
    del inner  # let the finished task be collected
    await _collected()

    assert loop_errors == []


# -- to_thread_timed_from_start ------------------------------------------------------------------------------------

_BUDGET = 0.2
_caller_value: contextvars.ContextVar[str] = contextvars.ContextVar("caller_value", default="unset")


@pytest.fixture
async def busy_pool() -> AsyncIterator[threading.Event]:
    """The loop's default executor is one thread, held until the returned event is set: later calls queue behind it."""
    pool = ThreadPoolExecutor(max_workers=1)
    asyncio.get_running_loop().set_default_executor(pool)
    free = threading.Event()
    pool.submit(free.wait, _WAIT)
    yield free
    free.set()
    pool.shutdown(wait=False, cancel_futures=True)


async def _drained() -> None:
    """Every job queued before this one has run (or was dropped)."""
    await asyncio.to_thread(lambda: None)


async def test_the_timed_call_returns_its_result_and_raises_its_error() -> None:
    def fails() -> None:
        raise ValueError("bad block")

    assert await to_thread_timed_from_start(lambda: 7, _BUDGET) == 7
    with pytest.raises(ValueError, match="bad block"):
        await to_thread_timed_from_start(fails, _BUDGET)


async def test_the_timed_call_sees_the_callers_context() -> None:
    _caller_value.set("org-1")
    assert await to_thread_timed_from_start(_caller_value.get, _BUDGET) == "org-1"


async def test_a_call_that_ends_within_its_budget_is_not_cut_short() -> None:
    started, release = threading.Event(), threading.Event()

    def split() -> bool:
        started.set()
        return release.wait(_WAIT)

    call = asyncio.ensure_future(to_thread_timed_from_start(split, 30))
    assert await asyncio.to_thread(started.wait, _WAIT)
    release.set()

    assert await call is True


async def test_the_budget_starts_when_the_thread_starts_not_when_the_loop_hears_of_it() -> None:
    started, release = threading.Event(), threading.Event()

    def split() -> str:
        started.set()
        release.wait(_WAIT)
        return "split"

    call = asyncio.ensure_future(to_thread_timed_from_start(split, _BUDGET))
    await asyncio.sleep(0)  # the call reaches its thread
    assert started.wait(_WAIT)
    time.sleep(_BUDGET * 3)  # the loop is blocked: the thread's start is posted but not yet heard, past the whole budget
    release.set()

    with pytest.raises(TimeoutError):
        await call


async def test_time_queued_for_a_thread_is_not_counted(busy_pool: threading.Event) -> None:
    call = asyncio.ensure_future(to_thread_timed_from_start(lambda: "split", _BUDGET))
    done, _ = await asyncio.wait({call}, timeout=_BUDGET * 3)
    assert not done  # queued past its budget, and not timed out

    busy_pool.set()
    assert await call == "split"


async def test_run_time_is_counted_after_queueing(busy_pool: threading.Event) -> None:
    release = threading.Event()
    call = asyncio.ensure_future(to_thread_timed_from_start(lambda: release.wait(_WAIT), _BUDGET))
    await asyncio.wait({call}, timeout=_BUDGET * 3)
    busy_pool.set()
    try:
        done, _ = await asyncio.wait({call}, timeout=_WAIT)
        assert done and isinstance(call.exception(), TimeoutError)  # its own timeout, before the release
    finally:
        release.set()


async def test_a_call_that_runs_too_long_times_out_and_its_thread_runs_on() -> None:
    release, finished = threading.Event(), threading.Event()

    def stuck() -> None:
        release.wait(_WAIT)
        finished.set()

    with pytest.raises(TimeoutError):
        await to_thread_timed_from_start(stuck, _BUDGET)
    assert not finished.is_set()

    release.set()
    assert await asyncio.to_thread(finished.wait, _WAIT)


async def test_a_call_cancelled_while_queued_never_runs(busy_pool: threading.Event) -> None:
    ran = threading.Event()
    call = asyncio.ensure_future(to_thread_timed_from_start(ran.set, 60))
    await asyncio.sleep(0)  # submitted: to_thread submits in the task's first step
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    busy_pool.set()
    await _drained()
    assert not ran.is_set()


async def test_a_call_cancelled_as_its_thread_starts_reports_nothing(
    busy_pool: threading.Event, loop_errors: list[str]
) -> None:
    started, release = threading.Event(), threading.Event()

    def work() -> None:
        started.set()
        release.wait(_WAIT)

    call = asyncio.ensure_future(to_thread_timed_from_start(work, 60))
    await asyncio.sleep(0)
    call.cancel()  # its step is queued before the thread's start callback ...
    busy_pool.set()
    assert started.wait(_WAIT)  # ... which the thread posts while this blocks the loop
    with pytest.raises(asyncio.CancelledError):
        await call
    await _collected()
    release.set()

    assert loop_errors == []


async def test_the_callers_deadline_still_ends_a_queued_call(busy_pool: threading.Event) -> None:
    ran = threading.Event()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(_BUDGET):
            await to_thread_timed_from_start(ran.set, 60)

    busy_pool.set()
    await _drained()
    assert not ran.is_set()
