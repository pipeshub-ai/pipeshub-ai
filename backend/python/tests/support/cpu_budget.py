"""CPU time of the calling thread, with the cyclic collector paused, for a bound on work the code does itself.

A wall-clock delta also holds the time the process spent off the CPU, which a full gate on the shared host makes
seconds long. ``time.thread_time()`` does not, but a collection of a worker's large heap still lands in whichever
test triggers it (a 3.6 s CPU "stall" on a gate for a stream that takes 0.4 ms alone, WALLCLOCK-1). With the
collector paused for the block, the reading is the code's own work: use it to hold a guard against quadratic or
catastrophic work (minutes when it regresses, milliseconds when it holds) to a bound with that margin.

It counts this thread only: work handed to another thread or process is not in it.
"""

from __future__ import annotations

import contextlib
import gc
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


@dataclass
class CpuReading:
    seconds: float = 0.0


def cost_problem(work: Callable[[int], object], size: int, *, enough: float) -> str | None:
    """What is wrong with the cost of ``work(size)``, or None. Within ``enough`` CPU seconds it passes. Above that it still passes when it
    grew in step with its input: coverage makes pure Python about ten times slower, so a fixed number of seconds alone
    fails linear code there. Four times the input costs linear work 4 times as much and quadratic work 16 times."""
    with thread_cpu() as whole:
        work(size)
    if whole.seconds < enough:
        return None
    with thread_cpu() as quarter:
        work(size // 4)
    if whole.seconds < 8 * quarter.seconds:
        return None
    return f"size {size} took {whole.seconds:.1f}s of CPU and a quarter of it {quarter.seconds:.1f}s: more than linear"


@contextlib.contextmanager
def thread_cpu() -> Iterator[CpuReading]:
    reading = CpuReading()
    collecting = gc.isenabled()
    gc.disable()
    started = time.thread_time()
    try:
        yield reading
    finally:
        reading.seconds = time.thread_time() - started
        if collecting:
            gc.enable()
