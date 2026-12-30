"""How many indexing model calls one process keeps in flight when the operator set no number.

The start is low, so that a busy index leaves the provider's rate limit room for chat. A long queue behind a provider that
serves every call then waits for nothing: the limit grows one call at a time while calls wait for a slot and every answer
comes back in time, up to a ceiling. One refusal (a 429, a failure, a hang) takes it back to the start at once and holds it
there, longer each time a refusal follows soon after a hold, so the process never settles above what the provider takes.

Slower answers count as a refusal: a model server that queues requests never refuses one, it answers all of them late, chat's
too. So two rounds in a row that took ``SLOWER`` times what they took at the start take the limit back, for longer than a
refusal: how much such a server serves at once does not change in minutes.

An operator's number (``INDEXING_LLM_MAX_CONCURRENCY``) is kept as it is and nothing here runs.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.services.llm_gateway.limiter import CrossLoopSemaphore

#: The least time between two steps up. With the answers a step needs, calls of four seconds reach 12 from 4 in about two minutes.
STEP_SECONDS = 5.0
#: How long the limit stays at the start after a refusal; doubled while refusals return within ``CALM_SECONDS`` of the hold's end.
HOLD_SECONDS = 120.0
MAX_HOLD_SECONDS = 1800.0
SLOW_HOLD_SECONDS = 600.0
CALM_SECONDS = 600.0
#: A round of answers this many times slower than at the start means that the calls wait at the provider.
SLOWER = 1.25
#: The fewest answers a round is judged by (calls differ in length: fewer would often look slower by chance), and the weight
#: of a round in the average at the start.
ROUND_CALLS = 24
BASELINE_WEIGHT = 0.3

logger = logging.getLogger(__name__)


class AdaptiveLimit:
    """Moves a semaphore's limit between ``floor`` and ``ceiling``. Called from any thread, once per finished call.

    ``jobs`` is the cap on the jobs that make the calls. It follows the limit: more jobs than calls would keep every slot full
    at the start too, where one job's own work used to leave room between its calls.
    """

    def __init__(
        self, limiter: CrossLoopSemaphore, *, ceiling: int, jobs: CrossLoopSemaphore | None = None, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limiter = limiter
        self._jobs = jobs
        self._floor = limiter.limit
        self._ceiling = max(ceiling, self._floor)
        self._clock = clock
        self._lock = threading.Lock()
        self._served = 0  # answers of this round, and the seconds they took
        self._seconds = 0.0
        self._changed_at = clock()
        self._slow_rounds = 0
        self._hold_until = 0.0
        self._hold_s = HOLD_SECONDS
        self._baseline_s: float | None = None  # what an answer takes at the start; None until a round was measured there

    @property
    def ceiling(self) -> int:
        return self._ceiling

    def served(self, seconds: float) -> None:
        """A call was answered after ``seconds`` (its wait for a slot not counted)."""
        with self._lock:
            limit, now = self._limiter.limit, self._clock()
            self._served += 1
            self._seconds += seconds
            if self._served < max(limit, ROUND_CALLS) or now - self._changed_at < STEP_SECONDS:
                return
            took = self._seconds / self._served
            if limit == self._floor:
                self._baseline_s = took if self._baseline_s is None else self._baseline_s + BASELINE_WEIGHT * (took - self._baseline_s)
            elif self._baseline_s is not None and took > SLOWER * self._baseline_s:
                self._slow_rounds += 1  # one round can be slow by chance
                if self._slow_rounds > 1:
                    self._back(now, SLOW_HOLD_SECONDS, "answers became slower")
                else:
                    self._set(limit, now)
                return
            self._slow_rounds = 0
            waiting = self._limiter.waiting or (self._jobs is not None and self._jobs.waiting)
            grows = limit < self._ceiling and waiting and now >= self._hold_until
            self._set(limit + 1 if grows else limit, now)

    def refused(self) -> None:
        """The provider refused or failed a call: back to the start, and stay there for a while."""
        with self._lock:
            now = self._clock()
            if now >= self._hold_until:  # else a call sent before the limit came down: one incident is one hold
                self._back(now, HOLD_SECONDS, "the provider refused a call")

    def _back(self, now: float, hold_s: float, why: str) -> None:
        again = self._hold_until > 0 and now - self._hold_until < CALM_SECONDS
        self._hold_s = min(MAX_HOLD_SECONDS, max(hold_s, self._hold_s * 2)) if again else hold_s
        self._slow_rounds = 0
        self._hold_until = now + self._hold_s
        if self._limiter.limit > self._floor:
            logger.info("Indexing model calls in flight: %d -> %d for %.0f s, %s", self._limiter.limit, self._floor, self._hold_s, why)
        self._set(self._floor, now)

    def _set(self, limit: int, now: float) -> None:
        """Start a new round, at ``limit``."""
        self._served = 0
        self._seconds = 0.0
        self._changed_at = now
        if limit != self._limiter.limit:
            self._limiter.set_limit(limit)
            if self._jobs is not None:
                self._jobs.set_limit(limit)
