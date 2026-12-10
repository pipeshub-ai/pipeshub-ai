"""Redis reads and writes that only help, and must not slow the work they sit beside.

A record event reads the paid-result delete markers and the replay set. Neither is needed for the event to succeed: an
unreadable marker leaves the graph to decide, an unreadable replay set means the event runs again. But the standard
client retries a failed command three times with backoff (1 s, 2 s, 4 s) and waits up to 5 s to connect, so while Redis was
down every event paid about 7 s for each such call, and the only trace was a debug line.

``ADVISORY_OPTIONS`` is the client for these calls: no retry, a 1 s connect and read limit. ``Outage`` remembers that a
call failed, so the calls after it fail at once for ``window_s`` seconds instead of each waiting out the limit, and says so
once per window as a warning. Anything that needs the retries (a lock a worker holds, a write another service polls for)
keeps the standard client.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from app.services.redis.config import ClientOptions

if TYPE_CHECKING:
    import logging
    from collections.abc import Callable

ADVISORY_OPTIONS = ClientOptions(
    decode_responses=True,
    retry_attempts=0,
    socket_timeout_seconds=1.0,
    socket_connect_timeout_seconds=1.0,
)

OUTAGE_WINDOW_SECONDS = 30.0

#: Longest the first advisory call waits to build its client (its address is read from the configuration store, on the standard client).
ADVISORY_SETUP_TIMEOUT_SECONDS = 2.0


class RedisAdvisoryDown(ConnectionError):
    """Raised for an advisory call made inside the window after a failed one, without touching Redis."""


class Outage:
    """Whether advisory Redis calls failed recently. One per owner of an advisory client."""

    def __init__(
        self, logger: logging.Logger, what: str, *, window_s: float = OUTAGE_WINDOW_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._logger = logger
        self._what = what
        self._window_s = window_s
        self._clock = clock
        self._until = 0.0

    def check(self) -> None:
        """Raises ``RedisAdvisoryDown`` while a recent call's failure is remembered."""
        if self._clock() < self._until:
            raise RedisAdvisoryDown(f"{self._what}: Redis failed a moment ago")

    def failed(self, exc: BaseException) -> None:
        """Remember a failure; the first of a window is a warning, the rest of it are silent."""
        now = self._clock()
        if now >= self._until:
            self._logger.warning(
                "%s: Redis is not answering (%s); these calls are skipped for %d s and the work goes on without them",
                self._what, type(exc).__name__, int(self._window_s),
            )
        self._until = now + self._window_s

    def ok(self) -> None:
        self._until = 0.0
