"""The product's ``now``: one seam every relative date reads, so a test pins it instead of the process clock.

A request that carries its own time (chat sends ``currentTime``) is read at that time; everything else reads ``now_ms()``.
Tests replace the clock with ``use_clock``; nothing reads an environment variable for it.
"""

from __future__ import annotations

import contextlib
import time
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_clock: ContextVar[Callable[[], int] | None] = ContextVar("product_clock", default=None)
_monotonic: ContextVar[Callable[[], float] | None] = ContextVar("product_monotonic", default=None)


def _system_ms() -> int:
    return int(time.time() * 1000)


def now_ms() -> int:
    """Epoch milliseconds now, from the clock in effect."""
    clock = _clock.get()
    return clock() if clock is not None else _system_ms()


@contextlib.contextmanager
def use_clock(clock: Callable[[], int] | int) -> Iterator[None]:
    """Read ``now`` from ``clock`` (a callable, or a fixed epoch ms) inside the block."""
    fixed = clock if callable(clock) else (lambda: int(clock))
    token = _clock.set(fixed)
    try:
        yield
    finally:
        _clock.reset(token)


def monotonic() -> float:
    """Seconds on the clock deadlines are measured by (``time.monotonic`` unless a test replaced it)."""
    clock = _monotonic.get()
    return clock() if clock is not None else time.monotonic()


@contextlib.contextmanager
def use_monotonic(clock: Callable[[], float]) -> Iterator[None]:
    """Measure deadlines by ``clock`` inside the block."""
    token = _monotonic.set(clock)
    try:
        yield
    finally:
        _monotonic.reset(token)


__all__ = ["monotonic", "now_ms", "use_clock", "use_monotonic"]
