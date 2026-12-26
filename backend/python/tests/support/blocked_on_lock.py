"""Release a lock only once another thread is waiting for it, as an order, not a delay (WALLCLOCK-1).

A test that holds the SQLite write lock and wants a writer to queue behind it used to release the holder from a timer, which passes without the
contention when the host is slow. Here the writer runs in a thread, and the holder is released when that thread is seen inside ``BEGIN IMMEDIATE``, which
is where SQLite makes it wait. The hang guard (``tests.support.settle.SETTLE_S``) ends the wait if the writer never gets there.
"""

from __future__ import annotations

import sys
import threading
import time
from typing import TYPE_CHECKING, TypeVar

from tests.support.settle import SETTLE_S

if TYPE_CHECKING:
    from collections.abc import Callable

T = TypeVar("T")
POLL_S = 0.002  # the poll of another thread's frame, not a wait for an outcome
STILL_POLLS = 25  # a thread seen on the same source line this many polls running is blocked there (a runnable one moves on within a poll or two)


def run_waiting_for(call: Callable[[], T], release: Callable[[], object]) -> T:
    """``call()``'s result, having released the holder (``release()``) only after the call's thread stood still on one source line: blocked in SQLite on
    the lock the holder keeps (the first write also makes the schema, so it may wait at more than one line, and either is the wait this stands for)."""
    out: list[T] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            out.append(call())
        except BaseException as exc:  # handed to the test thread
            errors.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    deadline = time.monotonic() + SETTLE_S
    reached, last, still = False, None, 0
    try:
        while time.monotonic() < deadline and worker.is_alive():
            frame = sys._current_frames().get(worker.ident or 0)
            here = (frame.f_code.co_filename, frame.f_lineno) if frame is not None else None
            still = still + 1 if here is not None and here == last else 0
            last = here
            if still >= STILL_POLLS:
                reached = True
                break
            time.sleep(POLL_S)
    finally:
        release()
    worker.join(SETTLE_S)
    assert not worker.is_alive(), "the call did not finish once the holder was released"
    if errors:
        raise errors[0]
    assert reached, "the call finished without ever waiting: the test did not exercise the contention"
    return out[0]
