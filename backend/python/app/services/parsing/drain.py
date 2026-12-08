"""The parsing service's own stopping, as a request can see it.

uvicorn drains the requests in flight when the process gets SIGTERM, and the kubelet kills it at the end of the grace
period. A parse still running then is cut with no answer, which the caller cannot tell from a file that killed the
process. This module lets the service answer instead: it records when the stop began, and the parse route answers a
parse still running at a deadline (``PARSING_DRAIN_ANSWER_SECONDS`` after it began) with a 503 marked
``X-Parsing-Draining: 1``, which the indexing side sends again to another pod without counting a failure.

``install_drain_notice`` wraps the handlers uvicorn installed; uvicorn stays the only owner of the shutdown.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
from typing import TYPE_CHECKING, Any

from fastapi import status
from fastapi.responses import JSONResponse

from app.core.org_context import spawn_in_request
from app.services.parsing.interface import DRAIN_MARK_HEADER, ParseErrorCode
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Coroutine

logger = logging.getLogger(__name__)

DEFAULT_DRAIN_ANSWER_SECONDS = 60.0
# How long the marked answer waits for a parse cut at the deadline to unwind. The answer interval is set 20 s under the
# kill, so this keeps the answer well inside it.
CANCEL_CLEANUP_WAIT_S = 5.0
# How long the service's shutdown waits for the clean-up of parses cut at the deadline, before it closes what they write through.
UNWIND_JOIN_SECONDS = 20.0
# Parses cut at the deadline that are still unwinding after their answer went out: held so they are not collected.
_unwinding: set[asyncio.Task[Any]] = set()
_WRAPPED = "_parsing_drain_wrapped"


def _wake(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


class DrainNotice:
    """Whether this process was told to stop, and when (monotonic).

    ``wait`` may be called from any event loop, one after the other (the notice lives as long as the process, and a
    test runs a loop per test): each call waits on a future of its own loop, not on an event bound to the first one."""

    def __init__(self) -> None:
        self._waiters: list[asyncio.Future[None]] = []
        self._set_at: float | None = None

    @property
    def is_set(self) -> bool:
        return self._set_at is not None

    @property
    def set_at(self) -> float | None:
        return self._set_at

    def set(self) -> None:
        """Record the stop (once) and wake the waiters, each on its own loop."""
        if self._set_at is None:
            self._set_at = time.monotonic()
        waiters, self._waiters = self._waiters, []
        for waiter in waiters:
            if not waiter.done():
                with contextlib.suppress(RuntimeError):  # that waiter's loop is closed: nobody is waiting any more
                    waiter.get_loop().call_soon_threadsafe(_wake, waiter)

    async def wait(self) -> None:
        """Return once the stop has begun."""
        if self._set_at is not None:
            return
        waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append(waiter)
        try:
            await waiter
        finally:
            if waiter in self._waiters:
                self._waiters.remove(waiter)

    def seconds_until_answer(self) -> float | None:
        """Seconds left until a parse still running must be answered; None before the stop began."""
        if self._set_at is None:
            return None
        return max(0.0, self._set_at + drain_answer_seconds() - time.monotonic())


_notice = DrainNotice()


def get_drain_notice() -> DrainNotice:
    return _notice


def reset_drain_notice() -> DrainNotice:
    """A fresh notice (tests)."""
    global _notice  # noqa: PLW0603
    _notice = DrainNotice()
    return _notice


def drain_answer_seconds() -> float:
    """How long after the stop began a parse still running is answered (``PARSING_DRAIN_ANSWER_SECONDS``, default 60)."""
    raw = os.getenv("PARSING_DRAIN_ANSWER_SECONDS", "")
    try:
        value = float(raw) if raw.strip() else DEFAULT_DRAIN_ANSWER_SECONDS
    except ValueError:
        return DEFAULT_DRAIN_ANSWER_SECONDS
    return value if value >= 0 else DEFAULT_DRAIN_ANSWER_SECONDS


def install_drain_notice(notice: DrainNotice | None = None) -> DrainNotice:
    """Wrap the SIGTERM and SIGINT handlers in place so that they also set the notice, then call the original.

    Call it from the app's startup, once uvicorn has installed its own handlers. A signal with no Python handler
    installed (or a thread that cannot set one) is left alone: the parse is then cut without a mark, which is counted.
    """
    notice = notice or get_drain_notice()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        original = signal.getsignal(signum)
        if not callable(original) or getattr(original, _WRAPPED, False):
            continue

        def wrapper(received: int, frame: Any, _original: Any = original) -> None:  # noqa: ANN401
            loop.call_soon_threadsafe(notice.set)
            _original(received, frame)

        setattr(wrapper, _WRAPPED, True)
        try:
            signal.signal(signum, wrapper)
        except ValueError:
            logger.warning("The stop notice could not be installed for %s: not the main thread", signum.name)
    return notice


def draining_response() -> JSONResponse:
    """The marked 503: the service is stopping, send the parse again."""
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        headers={DRAIN_MARK_HEADER: "1", "Retry-After": "1", "Connection": "close"},
        content={
            "success": False,
            "error": {
                "code": ParseErrorCode.PARSE_DRAINING.value,
                "message": "The parsing service is stopping; send the file again.",
                "details": {},
            },
        },
    )


async def until_drain_deadline(parse: Coroutine[Any, Any, JSONResponse]) -> JSONResponse:
    """Run *parse*, unless this process is stopping: then answer it with the marked 503 (``draining_response``).

    A request that arrives once the stop has begun is answered at once, before any parse work. One already running when
    it begins is let run until ``PARSING_DRAIN_ANSWER_SECONDS`` after it, then cancelled (its paid-output manifest is
    abandoned as for any failed parse) and answered, so the caller hears of the cut instead of seeing the connection die.
    The answer waits at most ``CANCEL_CLEANUP_WAIT_S`` for that cancellation to unwind; the rest of the clean-up carries on
    after the answer.
    """
    notice = get_drain_notice()
    if notice.is_set:
        parse.close()
        log_event(logger, "parse.drain_answered", level=logging.INFO, outcome="refused_while_stopping")
        return draining_response()
    work = spawn_in_request(parse, name="parse")
    stopping = spawn_in_request(notice.wait(), name="parse-drain-notice")
    cancelled_at_deadline = False
    try:
        await asyncio.wait({work, stopping}, return_when=asyncio.FIRST_COMPLETED)
        if not work.done():
            await asyncio.wait({work}, timeout=notice.seconds_until_answer())
        if work.done():
            return work.result()
        work.cancel()
        cancelled_at_deadline = True
        # The clean-up of a cancelled parse writes to the paid-output store, whose steps are each bounded far beyond the
        # margin left before the kill: the answer must not wait for all of it.
        await asyncio.wait({work}, timeout=CANCEL_CLEANUP_WAIT_S)
        if not work.done():
            _unwinding.add(work)
            work.add_done_callback(_forget_unwound)
        log_event(logger, "parse.drain_answered", level=logging.WARNING, outcome="drained", answer_seconds=drain_answer_seconds())
        return draining_response()
    except asyncio.CancelledError:
        # The request itself was cancelled: the parse goes with it, and its clean-up runs before this returns, as it
        # did when the parse ran in the request's own task.
        if not cancelled_at_deadline:
            # A second cancel would cut short the clean-up the deadline's cancel already started.
            work.cancel()
        await asyncio.wait({work})
        raise
    finally:
        stopping.cancel()


def _forget_unwound(task: asyncio.Task[Any]) -> None:
    _unwinding.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.warning("A parse cut at the drain deadline failed while it unwound: %s", type(task.exception()).__name__)


async def join_unwinding_parses(timeout: float) -> None:
    """Wait up to *timeout* seconds for the parses cancelled at the deadline to finish their clean-up.

    Called once from the service's shutdown, before it closes the pools and stores the clean-up writes through: the
    answer did not wait for it, and uvicorn does not track the child task that runs it."""
    pending = {task for task in _unwinding if not task.done()}
    if pending:
        await asyncio.wait(pending, timeout=timeout)
