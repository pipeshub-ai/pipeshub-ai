"""One pause per provider key, shared by every indexing embedding call of the process, while the provider answers 429.

A key with a configured rate limit has the shared bucket (``rate_bucket``), which paces the whole fleet. Most keys have none:
then a 429 was each call's own affair. Every batch in flight repeated its request within a second or two, spent its attempts
together with the others, and the provider went on refusing them all, the searches on the same key included.

Here the first 429 stops the key's further indexing requests for the provider's ``Retry-After``, or, when it names none, for a
wait that doubles from ``BASE_S`` to ``MAX_S`` while nothing is served. After it they go out one at a time, ``interval`` apart: a
refusal doubles the interval and each answer shortens it by a tenth, until the key is unpaced again. So the calls settle just
under what the provider allows. A refusal of a request that was already on its way when the pause began says nothing new.

Searches never wait here: only indexing calls ask for a turn.
"""

from __future__ import annotations

import asyncio
import random
import threading
import time
from typing import TYPE_CHECKING, Any

from app.services.llm_gateway.fleet_breaker import credential_of, provider_pk
from app.services.spend_guard.retry_policy import MAX_TOTAL_SLEEP_S, clamp_retry_after

if TYPE_CHECKING:
    from collections.abc import Callable

BASE_S = 2.0
MAX_S = 60.0
#: Seconds between two requests after the first refusal, the most it grows to, and below which the key is unpaced again.
INTERVAL_FIRST_S = 0.25
INTERVAL_MAX_S = 30.0
INTERVAL_OFF_S = 0.01
_SPEED_UP = 0.9
#: Work handed back comes again up to this share later than its wait, so it does not all come at once.
_LATER_SHARE = 0.25


class ThrottlePause:
    """The pause and pace of one provider key. Thread-safe: indexing runs on more than one event loop."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._began = float("-inf")  # of the last pause
        self._until = float("-inf")
        self._next = float("-inf")  # the next free turn
        self._interval = 0.0
        self._refused_in_a_row = 0

    def note(self, retry_after: float | None, *, sent_at: float) -> float:
        """A 429 to a request sent at ``sent_at`` (this clock): start or extend the pause. Returns what is left of it."""
        asked = clamp_retry_after(retry_after) or 0.0
        with self._lock:
            now = self._clock()
            if sent_at < self._began:
                self._until = max(self._until, now + asked)
                self._next = max(self._next, self._until)
            else:
                self._refused_in_a_row += 1
                self._interval = min(INTERVAL_MAX_S, max(INTERVAL_FIRST_S, self._interval * 2))
                self._began = now
                self._until = max(self._until, now + (asked or min(MAX_S, BASE_S * 2 ** min(self._refused_in_a_row - 1, 10))))
                self._next = self._until  # turns given out before are taken again
            return max(0.0, self._until - now)

    def served(self, *, sent_at: float) -> None:
        """The provider answered a request sent at ``sent_at``."""
        with self._lock:
            if sent_at < self._began or not self._interval:
                return
            self._refused_in_a_row = 0
            self._interval *= _SPEED_UP
            if self._interval < INTERVAL_OFF_S:
                self._interval = 0.0

    def remaining(self) -> float:
        with self._lock:
            return max(0.0, self._until - self._clock())

    def _turn(self, allowance: float) -> tuple[float, float, bool]:
        """``(seconds until this call's turn, the end of the pause it was given in, whether it was taken)``."""
        with self._lock:
            now = self._clock()
            at = max(now, self._until, self._next if self._interval else now)
            if at - now > allowance:
                return at - now, self._until, False
            self._next = at + self._interval
            return at - now, self._until, True

    async def wait_turn(self, *, slept_s: float = 0.0, progress: Any = None) -> float:  # noqa: ANN401 - IndexProgress
        """Wait until this call may be sent; returns the seconds waited. Raises ``EmbeddingRateLimited`` when that is
        longer than what the call may still sleep (``MAX_TOTAL_SLEEP_S`` less ``slept_s``): the work is then deferred."""
        from app.services.llm_gateway.embedding_gateway import EmbeddingRateLimited

        waited = 0.0
        while True:
            delay, until, taken = self._turn(MAX_TOTAL_SLEEP_S - slept_s - waited)
            if not taken:
                later = delay * random.uniform(1.0, 1.0 + _LATER_SHARE)  # spacing, not a secret
                raise EmbeddingRateLimited(
                    f"the embedding provider is limiting requests; asked again in {later:.0f}s", retry_after=later,
                )
            if delay <= 0:
                return waited
            if progress is not None:
                progress.pause()  # a throttled provider is not a stalled record
            try:
                await asyncio.sleep(delay)
            finally:
                if progress is not None:
                    progress.resume()
            waited += delay
            with self._lock:
                if self._until == until:  # no refusal made the pause longer meanwhile: the turn stands
                    return waited


_pauses: dict[str, ThrottlePause] = {}
_pauses_lock = threading.Lock()


def pause_of(embeddings: object) -> ThrottlePause:
    """The pause of the provider key ``embeddings`` uses: its class, model, endpoint and credential."""
    from app.services.llm_gateway.embed_rate import unwrap_embeddings
    from app.services.llm_gateway.gateway import provider_key

    client = unwrap_embeddings(embeddings)
    key = provider_pk(provider_key(client), credential_of(client))
    with _pauses_lock:
        return _pauses.setdefault(key, ThrottlePause())


def forget_pauses() -> None:
    """Drop every pause (tests)."""
    with _pauses_lock:
        _pauses.clear()
