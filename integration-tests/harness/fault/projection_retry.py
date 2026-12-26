"""How long the fault worker waits for the journal before it reports a failed projection.

The projection (checker step (c)) reads the session's journal back through Node once the run has finished. A
scenario can take that Node away at that moment on purpose: a graceful stop answers the claim, finishes the run
through the stopping Node, and the single-Node topology then restarts it on the same port. The balancer in front of
the worker refuses connections until the Node is ready again, which took 10.5 to 12 s on CI runners. A retry count
(ten tries a second apart) gave up before the restart finished; the wait is a deadline that covers the restart
instead, and the loop ends the moment the journal answers.

Only a journal that is unavailable (``JournalUnavailable``, or a raw transport error) is waited for. Any other
failure is a bug in the projection and is raised at once, so the checker reports it as it is.

The worker writes its disposition only after this returns or raises, so whoever waits for the disposition waits at
least ``JOURNAL_RETURN_DEADLINE_S`` (``DISPOSITION_WAIT_S``, with a margin). Worker stop budgets in the scenarios are
at least the deadline too (a draining worker is also capped by its own drain time, 30 s).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

import httpx
from harness_core.journal.types import JournalUnavailable

T = TypeVar("T")

# From the end of the run to the Node answering again: a stop that drains, the restart, and its start-up under CI load
# (10.5 to 17 s observed).
JOURNAL_RETURN_DEADLINE_S = 40.0
# What the checker waits for the worker's disposition: the projection's deadline plus a margin for the write.
DISPOSITION_WAIT_S = JOURNAL_RETURN_DEADLINE_S + 10.0
JOURNAL_AWAY: tuple[type[Exception], ...] = (JournalUnavailable, httpx.TransportError)
RETRY_INTERVAL_S = 0.5


async def read_when_journal_returns(
    read: Callable[[], Awaitable[T]],
    *,
    deadline_s: float = JOURNAL_RETURN_DEADLINE_S,
    interval_s: float = RETRY_INTERVAL_S,
    away: tuple[type[Exception], ...] = JOURNAL_AWAY,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    """``read()``'s result; an ``away`` failure is retried until ``deadline_s`` has passed, then the last one is
    raised. Any other exception is raised at once. A read still running at the deadline is cut off and counts as the
    journal being away."""
    started = clock()
    last: Exception | None = None
    while True:
        left = deadline_s - (clock() - started)
        try:
            # One attempt gets what is left of the deadline, so a slow read cannot outlast the checker's wait.
            async with asyncio.timeout(max(left, 0.0)) as cutoff:
                return await read()
        except away as exc:
            last = exc
        except TimeoutError:
            # Only the deadline's own cut-off is the journal being away; a TimeoutError the read raised is its own.
            if not cutoff.expired():
                raise
            raise last or JournalUnavailable(f"journal did not answer within {deadline_s:g} s") from None
        if clock() - started + interval_s > deadline_s:
            raise last
        await sleep(interval_s)
