"""Run a synchronous call in a thread: kept to its end on a cancellation, or timed from when a thread starts it."""

from __future__ import annotations

import asyncio
import contextvars
import functools
from typing import TYPE_CHECKING, ParamSpec, TypeVar

from app.core.org_context import spawn_in_request

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from concurrent.futures import Executor

_T = TypeVar("_T")
_P = ParamSpec("_P")


async def to_thread_settled(fn: Callable[[], _T]) -> _T:
    """``asyncio.to_thread`` that waits for its thread before a cancellation goes on.

    A cancelled ``to_thread`` cannot stop the synchronous SDK call already running in its thread; the call would still send,
    after the caller was told the work was cancelled and with nobody left to count the request. The thread is kept running
    to its end (bounded by the SDK's own timeout), and only then is the cancellation raised, so the request is counted by the
    wire scope of the attempt and no request leaves after the hand-back.
    """
    return await settle_through_cancellation(spawn_in_request(_in_thread(fn), name="image_embedding_thread"))


async def settle_through_cancellation(work: Awaitable[_T]) -> _T:
    """Await ``work`` to its end even when the caller is cancelled, once or again while it waits; then raise that cancellation.

    For work that cannot be stopped (a thread already running) or whose clean-up must finish first (giving back what it holds).
    ``work`` is never cancelled from here. A second cancellation of the caller does not end the wait: a bare
    ``except CancelledError: await ...`` would let it through while the work still runs.
    """
    future = asyncio.ensure_future(work)
    # once the caller has gone on, nobody reads the outcome: a failure would log "never retrieved"
    future.add_done_callback(lambda f: f.cancelled() or f.exception())
    cancelled: asyncio.CancelledError | None = None
    while not future.done():
        try:
            await asyncio.wait({future})
        except asyncio.CancelledError as e:
            cancelled = cancelled or e
    if cancelled is not None:
        raise cancelled
    return future.result()


async def _in_thread(fn: Callable[[], _T]) -> _T:
    return await asyncio.to_thread(fn)


async def to_thread_in(executor: Executor | None, fn: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """``asyncio.to_thread`` on ``executor`` (None: the loop's default one), with the caller's context vars."""
    call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    return await asyncio.get_running_loop().run_in_executor(executor, call)


async def to_thread_timed_from_start(fn: Callable[[], _T], timeout_s: float, executor: Executor | None = None) -> _T:
    """``asyncio.to_thread`` under a timeout that starts when a thread picks the call up.

    The executor (the loop's default one unless ``executor`` is given) is shared, so a call can wait there behind other
    work; that wait is not the call's own time. ``TimeoutError`` once ``fn`` has run ``timeout_s`` (its thread runs on, as
    with ``wait_for``). Cancelled while queued, the call is dropped before it starts; the caller's own deadline bounds that
    wait.
    """
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(None) as budget:

        def start_clock(deadline: float) -> None:
            try:
                budget.reschedule(deadline)
            except RuntimeError:  # the caller left (cancelled) before the thread's start reached the loop
                return

        def run() -> _T:
            # The deadline is taken in the thread: time the loop is too busy to hear of the start is run time too.
            loop.call_soon_threadsafe(start_clock, loop.time() + timeout_s)
            return fn()

        return await to_thread_in(executor, run)
