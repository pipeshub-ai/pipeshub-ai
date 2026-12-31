"""How many indexing model calls one process keeps in flight when the operator set no number.

The start is low, so that a busy index leaves the provider's rate limit room for chat. A long queue behind a provider that
serves every call then waits for nothing: the limit grows one call at a time while calls wait for a slot and every answer
comes back in time, up to a ceiling. One refusal (a 429, a failure, a hang) takes it back to the start at once and holds it
there, longer each time a refusal follows soon after a hold, so the process never settles above what the provider takes.

Slower answers count as a refusal: a model server that queues requests never refuses one, it answers all of them late, chat's
too. So two rounds in a row that took ``SLOWER`` times what they took at the start take the limit back, for longer than a
refusal: how much such a server serves at once does not change in minutes.

When a person starts to use the same model the limit goes back to the start at once (``queries``) and grows again only as the
provider shows that it has room for both. Chat pays for a step too far on a server that queues, so a step is then judged
strictly: a server that is full answers in proportion to the calls in flight, and one round (of twice the
answers, to tell it from chance) that took half of that is enough to go back, for ``MAX_HOLD_SECONDS``. A
minute without a question gives the limit back that it had.

An operator's number (``INDEXING_LLM_MAX_CONCURRENCY``) is kept as it is and nothing here runs.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.services.llm_gateway.limiter import CallSlots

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

    The cap on the jobs that make the calls follows it (``CallSlots``): more jobs than calls would keep every slot full at the
    start too, where one job's own work used to leave room between its calls.
    """

    def __init__(
        self, limiter: CallSlots, *, ceiling: int, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limiter = limiter
        self._floor = limiter.limit
        self._ceiling = max(ceiling, self._floor)
        self._clock = clock
        self._lock = threading.Lock()
        self._served = 0  # answers of this round, and the seconds they took
        self._seconds = 0.0
        self._expected = 0.0  # the seconds they would have taken at the start
        self._by_kind: dict[str, list[float]] = {}  # at the start: answers and seconds of this round, for the baselines
        self._changed_at = clock()
        self._slow_rounds = 0
        self._hold_until = 0.0
        self._hold_s = HOLD_SECONDS
        self._queries = False
        self._before_queries = 0  # the limit to go back to when they stop
        # What an answer takes at the start, for each kind of call (a round with more long calls in it is no slower server).
        self._baseline_s: dict[str, float] = {}

    @property
    def ceiling(self) -> int:
        return self._ceiling

    def served(self, seconds: float, kind: str = "") -> None:
        """A call of ``kind`` was answered after ``seconds`` (its wait for a slot not counted)."""
        with self._lock:
            limit, now = self._limiter.limit, self._clock()
            self._served += 1
            if kind in self._baseline_s:
                self._seconds += seconds
                self._expected += self._baseline_s[kind]
            if limit == self._floor:
                seen = self._by_kind.setdefault(kind, [0, 0.0])
                seen[0] += 1
                seen[1] += seconds
            if self._served < max(limit, ROUND_CALLS * (2 if self._queries else 1)) or now - self._changed_at < STEP_SECONDS:
                return
            if limit == self._floor:
                for name, (count, spent) in self._by_kind.items():
                    before = self._baseline_s.get(name, spent / count)
                    self._baseline_s[name] = before + BASELINE_WEIGHT * (spent / count - before)
            elif self._seconds > self._slower(limit) * self._expected > 0:
                self._slow_rounds += 1  # one round can be slow by chance
                if self._slow_rounds > 1 or self._queries:
                    self._back(now, MAX_HOLD_SECONDS if self._queries else SLOW_HOLD_SECONDS, "answers became slower")
                else:
                    self._set(limit, now)
                return
            self._slow_rounds = 0
            waiting = self._limiter.waiting or self._limiter.jobs.waiting
            grows = limit < self._ceiling and waiting and now >= self._hold_until
            self._set(limit + 1 if grows else limit, now)

    def _slower(self, limit: int) -> float:
        return min(SLOWER, (1 + limit / self._floor) / 2) if self._queries else SLOWER

    def queries(self, active: bool) -> None:  # noqa: FBT001 - the one fact this reports
        """Whether people use the model now, as the shared budget last said."""
        with self._lock:
            if active == self._queries:
                return
            self._queries = active
            limit, now = self._limiter.limit, self._clock()
            if active:
                self._before_queries = limit
                target = self._floor
            else:
                target = max(limit, self._before_queries) if now >= self._hold_until else self._floor
            if target != limit:
                logger.info("Indexing model calls in flight: %d -> %d, people %s the model", limit, target, "use" if active else "stopped using")
                self._set(target, now)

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
        self._before_queries = self._floor
        self._hold_until = now + self._hold_s
        if self._limiter.limit > self._floor:
            logger.info("Indexing model calls in flight: %d -> %d for %.0f s, %s", self._limiter.limit, self._floor, self._hold_s, why)
        self._set(self._floor, now)

    def _set(self, limit: int, now: float) -> None:
        """Start a new round, at ``limit``."""
        self._served = 0
        self._seconds = self._expected = 0.0
        self._by_kind = {}
        self._changed_at = now
        if limit != self._limiter.limit:
            self._limiter.set_limit(limit)
