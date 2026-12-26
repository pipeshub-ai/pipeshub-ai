"""run_on_loop: a reply that arrived while the caller's loop was frozen."""
import asyncio
import threading
import time
from collections.abc import Iterator

import pytest

from app.utils.loop_bridge import run_on_loop


@pytest.fixture
def owner_loop() -> Iterator[asyncio.AbstractEventLoop]:
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    # run_on_loop refuses a loop that is not running, and thread.start() alone does not mean run_forever has begun.
    started = threading.Event()
    loop.call_soon_threadsafe(started.set)
    assert started.wait(5), "the owner loop never started"
    yield loop

    def _cancel_and_stop() -> None:
        for task in asyncio.all_tasks(loop):
            task.cancel()
        loop.call_soon(loop.stop)

    loop.call_soon_threadsafe(_cancel_and_stop)
    thread.join(timeout=5)
    loop.close()


async def _reply() -> str:
    return "ok"


async def _never() -> None:
    await asyncio.sleep(3600)


@pytest.mark.asyncio
async def test_reply_that_arrived_during_a_freeze_is_returned(owner_loop) -> None:
    task = asyncio.ensure_future(run_on_loop(owner_loop, _reply(), timeout=0.2))
    await asyncio.sleep(0)
    time.sleep(0.5)  # blocks this loop past the timeout; the reply lands meanwhile
    assert await task == "ok"


@pytest.mark.asyncio
async def test_a_reply_that_never_comes_names_the_operation(owner_loop) -> None:
    with pytest.raises(TimeoutError, match="_never"):
        await run_on_loop(owner_loop, _never(), timeout=0.1)


async def test_a_coroutine_cancelled_before_the_owning_loop_starts_it_is_closed() -> None:
    """The handed-over coroutine is the task's own, so a task cancelled before its first step closes it (no 'never awaited')."""
    import concurrent.futures
    import inspect

    from app.utils.loop_bridge import _hand_over

    owner = asyncio.new_event_loop()
    thread = threading.Thread(target=owner.run_forever, daemon=True)
    armed = threading.Event()

    def cancelling_factory(loop: asyncio.AbstractEventLoop, coro: object, **kwargs: object) -> asyncio.Task:
        task = asyncio.Task(coro, loop=loop, **kwargs)  # type: ignore[arg-type]
        if armed.is_set():
            armed.clear()
            task.cancel()          # synchronously, before the task's first step is run
        return task

    owner.set_task_factory(cancelling_factory)
    started: list[bool] = []

    async def work() -> None:
        started.append(True)

    coro = work()
    try:
        thread.start()
        armed.set()
        future = _hand_over(coro, owner)
        done, _ = await asyncio.get_running_loop().run_in_executor(None, concurrent.futures.wait, [future], 5)
        assert done == {future} and future.cancelled() and not started
        assert inspect.getcoroutinestate(coro) == inspect.CORO_CLOSED
    finally:
        if thread.is_alive():
            owner.call_soon_threadsafe(owner.stop)
            thread.join(5)
        owner.close()
