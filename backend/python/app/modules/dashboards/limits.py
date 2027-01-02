"""How much of the store one person's dashboards may take, and how long an answer may. Every number is here.

What one person may do is counted by leases in the store every process of the service shares
(``MessagingFactory.create_lease_manager``), so it holds however many processes answer. A lease that nobody gives back,
because its process died, runs out by itself. What everybody together may do is counted by each worker for itself
(``a_turn``): it is the worker's own connections and time that they share with chat and search.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections import Counter
from hashlib import sha256
from typing import TYPE_CHECKING, Final
from weakref import WeakKeyDictionary

from app.core.org_context import spawn_in_request
from app.utils import clock

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Collection

    from app.services.distributed.interface import IDistributedLeaseManager

# One answer runs this many queries of its page at a time.
RUNS_AT_ONCE: Final = 4
# Everybody: one worker runs this many of their queries at a time. Chat and search live on the same event loop, which is what
# runs short first: more turns finish no more tiles and make a chat wait longer.
RUNS_OF_A_WORKER: Final = 8
# Of those, one person's at most, so that whoever asks for much makes nobody else wait.
RUNS_OF_A_PERSON: Final = 3
# One person: answers being made at the same time (what one open page asks for at most: the queries without keys, two
# with keys, the slow tiles again), those of them that hold a key, and runs begun in a minute.
ANSWERS_AT_ONCE: Final = 4
KEYED_AT_ONCE: Final = 2
RUNS_A_MINUTE: Final = 60
# Seconds from the request to its answer; what is not ready is said to be slow, and asked for once more with FOLLOW_UP.
ANSWER_SECONDS: Final = 8.0
FOLLOW_UP_SECONDS: Final = 20.0
# A query that names something by its key. With nothing found that the person may open, or a place named that they are not
# shown, its answer is sent at this time, not earlier and not later, whatever happened inside.
KEYED_SECONDS: Final = 3.0
# What a finished answer waits at most to say when its sources were last read.
LAST_SYNC_SECONDS: Final = 0.5
# A run is not begun with less than this left of its answer's time: cut off so soon, it would say that there is too much to
# count, or that the store is down.
LEAST_RUN_SECONDS: Final = 1.0
# Kept back from the engine, so that a scan out of time gives what it has instead of being cut off.
ENGINE_MARGIN_SECONDS: Final = 0.5
# A query that showed nothing the person can open is not run again for so long, unless they ask.
QUIET_MINUTES: Final = 15
# So often, in as many minutes, a person's own asking runs such a query all the same.
AGAIN_IN_THE_QUIET: Final = 3
# A query gets FOLLOW_UP_SECONDS once in so many seconds.
FOLLOW_UP_EVERY_SECONDS: Final = 60.0

# After this many seconds a place is free again even if its process died holding it.
_LOST_AFTER_SECONDS: Final = 10.0


class OverLimit(Exception):
    """This person has as much under way as one person may. ``retry_after`` seconds are the same whoever asks for what."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("too many dashboard requests at once")
        self.retry_after = retry_after


class LimitsUnavailable(Exception):
    """The store that counts did not answer, so nothing may be started."""


class Places:
    """What one answer holds in the counts, until ``release``. Call that when the answer has been sent, not when the work
    is done, so that the next request is treated alike whatever this one did."""

    def __init__(self, leases: IDistributedLeaseManager, held: list[tuple[str, str]]) -> None:
        self._leases, self._held = leases, held

    async def release(self) -> None:
        held, self._held = self._held, []
        # A place that cannot be given back runs out by itself.
        await asyncio.gather(*(self._leases.release(pool, owner) for pool, owner in held), return_exceptions=True)


class Limits:
    def __init__(self, leases: IDistributedLeaseManager) -> None:
        self._leases = leases

    async def take(self, org_id: str, user_id: str, *, runs: int, keyed: bool, seconds: float) -> Places:
        """A place for one answer of ``runs`` runs. Raises OverLimit when the person has none left."""
        who, me = _digest(org_id, user_id), uuid.uuid4().hex
        term = seconds + _LOST_AFTER_SECONDS
        places = Places(self._leases, [])
        try:
            if not await self._hold(places, f"dashboards:answers:{who}", me, ANSWERS_AT_ONCE, term):
                raise OverLimit(int(KEYED_SECONDS))
            if keyed and not await self._hold(places, f"dashboards:keyed:{who}", me, KEYED_AT_ONCE, term):
                raise OverLimit(int(KEYED_SECONDS))
            # Never given back once all were taken: a run counts for the minute after it began.
            if not await self._all([(f"dashboards:minute:{who}", f"{me}:{n}") for n in range(runs)], RUNS_A_MINUTE, 60.0):
                raise OverLimit(60)
        except BaseException as exc:  # a caller that gives up too
            await places.release()
            if isinstance(exc, Exception) and not isinstance(exc, OverLimit):
                raise LimitsUnavailable from exc
            raise
        return places

    async def _hold(self, places: Places, pool: str, owner: str, limit: int, seconds: float) -> bool:
        # Noted before it is asked for: a claim whose answer never came may have been taken all the same.
        places._held.append((pool, owner))
        if await self._leases.try_acquire(pool, owner, limit, seconds):
            return True
        places._held.remove((pool, owner))
        return False

    async def _all(self, claims: list[tuple[str, str]], limit: int, seconds: float) -> bool:
        """Every one of ``claims``, or none. However this ends, none of them is still on its way."""
        taken = Places(self._leases, [])
        asked = [spawn_in_request(self._hold(taken, pool, owner, limit, seconds)) for pool, owner in claims]
        try:
            got = all(await asyncio.gather(*asked))
        except BaseException:
            for claim in asked:
                claim.cancel()
            await asyncio.wait(asked)
            await taken.release()
            raise
        if not got:
            await taken.release()
        return got

    async def more_time(self, org_id: str, user_id: str, queries: Collection[str]) -> bool:
        """Whether an answer over ``queries`` may take the time of a follow-up: none of them had it a moment ago."""
        me = uuid.uuid4().hex
        claims = [(f"dashboards:more:{_digest(org_id, user_id, query)}", me) for query in queries]
        try:
            return await self._all(claims, 1, FOLLOW_UP_EVERY_SECONDS)
        except Exception as exc:
            raise LimitsUnavailable from exc

    async def is_quiet(self, what: str) -> bool:
        """Whether ``what`` was hushed in the last ``QUIET_MINUTES``. Each minute has a mark of its own, and the marks of
        longer ago are not asked for: so looking, which extends the marks it finds, never keeps a query quiet longer."""
        now = _minute()
        marks = [(f"dashboards:quiet:{what}", str(now - back)) for back in range(QUIET_MINUTES)]
        return any((await self._leases.renew_many(marks, QUIET_MINUTES * 60.0)).values())

    async def again(self, what: str) -> bool:
        """Whether a person's own asking may still run ``what`` while it is quiet; counts it when it may."""
        return await self._leases.try_acquire(
            f"dashboards:again:{what}", uuid.uuid4().hex, AGAIN_IN_THE_QUIET, QUIET_MINUTES * 60.0)

    async def hush(self, what: str) -> None:
        await self._leases.try_acquire(f"dashboards:quiet:{what}", str(_minute()), QUIET_MINUTES, QUIET_MINUTES * 60.0)


class _Turns:
    """The turns of one worker. People stand in the line, not runs: whoever got a turn goes to its end, and whoever holds
    ``RUNS_OF_A_PERSON`` is passed over. Of one person's own runs the one with the least time left goes first."""

    def __init__(self) -> None:
        self._free = RUNS_OF_A_WORKER
        self._held: Counter[str] = Counter()
        self._line: dict[str, list[tuple[float, asyncio.Future[None]]]] = {}

    async def take(self, who: str, until: float) -> None:
        turn = asyncio.get_running_loop().create_future()
        self._line.setdefault(who, []).append((until, turn))
        self._hand_out()
        try:
            await turn
        except asyncio.CancelledError:
            if not turn.cancelled():  # it came as the wait for it ended
                self.give_back(who)
            raise

    def give_back(self, who: str) -> None:
        self._free += 1
        self._held[who] -= 1
        if not self._held[who]:
            del self._held[who]
        self._hand_out()

    def _hand_out(self) -> None:
        for who in list(self._line):
            # A wait that was cancelled is still listed until somebody looks here.
            self._line[who] = [run for run in self._line[who] if not run[1].done()]
            if not self._line[who]:
                del self._line[who]
        while self._free and (who := next((w for w in self._line if self._held[w] < RUNS_OF_A_PERSON), None)) is not None:
            runs = self._line.pop(who)
            run = min(runs, key=lambda run: run[0])
            runs.remove(run)
            if runs:
                self._line[who] = runs
            self._free -= 1
            self._held[who] += 1
            run[1].set_result(None)


# One for each loop, as the connections to the store are: a service answers on one.
_turns: WeakKeyDictionary[asyncio.AbstractEventLoop, _Turns] = WeakKeyDictionary()


@contextlib.asynccontextmanager
async def a_turn(org_id: str, user_id: str, until: float) -> AsyncIterator[None]:
    """One of the ``RUNS_OF_A_WORKER``, for a run of this person that is to end by ``until``. Whoever waits decides for how
    long: a wait that is cancelled takes none."""
    turns, who = _turns.setdefault(asyncio.get_running_loop(), _Turns()), _digest(org_id, user_id)
    await turns.take(who, until)
    try:
        yield
    finally:
        turns.give_back(who)


def _minute() -> int:
    return clock.now_ms() // 60_000


def _digest(*parts: str) -> str:
    return sha256("\x00".join(parts).encode()).hexdigest()[:32]


__all__ = [
    "AGAIN_IN_THE_QUIET",
    "ANSWERS_AT_ONCE",
    "ANSWER_SECONDS",
    "ENGINE_MARGIN_SECONDS",
    "FOLLOW_UP_EVERY_SECONDS",
    "FOLLOW_UP_SECONDS",
    "KEYED_AT_ONCE",
    "KEYED_SECONDS",
    "LAST_SYNC_SECONDS",
    "LEAST_RUN_SECONDS",
    "QUIET_MINUTES",
    "RUNS_AT_ONCE",
    "RUNS_A_MINUTE",
    "RUNS_OF_A_PERSON",
    "RUNS_OF_A_WORKER",
    "Limits",
    "LimitsUnavailable",
    "OverLimit",
    "Places",
    "a_turn",
]
