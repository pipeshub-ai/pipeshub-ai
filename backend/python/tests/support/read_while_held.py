"""Whether a call finishes while something else still holds a lock, asserted as an order, not a duration (WALLCLOCK-1).

"The read does not wait for the writer" is an order: the read returned while the writer still held the lock. A duration bound reads the host's clock,
which a busy gate host breaks. Here the call runs in a thread and the holder is released only after it returned; a call that waits for the holder
never returns, so the hang guard (``tests.support.settle.SETTLE_S``) ends the wait, the holder is released, and the failure names the call.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, TypeVar

from tests.support.settle import SETTLE_S

if TYPE_CHECKING:
    from collections.abc import Callable

T = TypeVar("T")


def returns_while_held(call: Callable[[], T], release: Callable[[], object]) -> T:
    """``call()``'s result, having asserted it returned before ``release()`` was called (``release`` lets go of whatever the call must not wait for)."""
    out: list[T] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            out.append(call())
        except BaseException as exc:  # handed to the test thread
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(SETTLE_S)
    finished = not thread.is_alive()
    if not finished:
        release()  # so the call can end, and the test can say what it waited for
        thread.join()
    assert finished, "the call waited for the holder to let go"
    if errors:
        raise errors[0]
    return out[0]


__all__ = ["returns_while_held"]
