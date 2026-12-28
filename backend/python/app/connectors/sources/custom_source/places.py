"""Who may work on a custom source push at once.

Places are counted in this process's memory: nothing is shared between processes,
so none is needed outside it, and a process that dies takes its places with it.
``async with places.take(...)`` gives the place back however the block ends, also
when the request is cancelled; the work in it must have its own time limit. It
yields a set: a task put into it keeps the place until the task ends, for work
that goes on after its request is gone.

The Node API counts its own the same way (``modules/custom_source/places.ts``);
both run the cases in ``contracts/custom-source/places-cases.json``.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .contract import LIMITS

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

WAIT_SECONDS = 5.0
MAX_RETRY_AFTER_SECONDS = 30
#: Orgs and sources whose last turn is remembered; a forgotten one counts as never served.
MAX_REMEMBERED = 10_000


@dataclass(frozen=True)
class Caps:
    process: int = LIMITS["requestsInFlightPerProcess"]
    org: int = LIMITS["requestsInFlightPerOrg"]
    source: int = LIMITS["requestsInFlight"]
    urgent: int = 2
    """Of ``process``, kept for urgent calls: one at a time for an org, on top of its own limit."""
    upload: int = LIMITS["uploadRequestsInFlight"]
    org_upload: int = 2
    """Of ``upload``, for one org."""
    waiting: int = 16
    """Requests of one org that may wait for a place; one more is refused at once."""
    urgent_waiting: int = 4
    """Of ``waiting``, only for urgent calls, so that ordinary requests cannot fill it."""


@dataclass(eq=False)
class Ticket:
    org: str
    source: tuple[str, str]
    """The org and the source: one org cannot use up another's source by naming it."""
    kind: str
    arrived: int
    kept: bool = False
    granted: asyncio.Future[None] | None = None


class _Held:
    """What the places held now count against, worked out once for a whole walk of the queue."""

    def __init__(self, held: dict[Ticket, None]) -> None:
        ordinary = [ticket for ticket in held if not ticket.kept]
        uploads = [ticket for ticket in ordinary if ticket.kind == "upload"]
        self.kept = len(held) - len(ordinary)
        self.kept_orgs = {ticket.org for ticket in held if ticket.kept}
        self.ordinary = len(ordinary)
        self.orgs = Counter(ticket.org for ticket in ordinary)
        self.sources = Counter(ticket.source for ticket in ordinary)
        self.uploads = len(uploads)
        self.org_uploads = Counter(ticket.org for ticket in uploads)


class PlaceRule:
    """The rule itself, with no clock: who holds a place and who gets the next one."""

    def __init__(self, caps: Caps) -> None:
        self.caps = caps
        self._held: dict[Ticket, None] = {}
        self._queue: dict[Ticket, None] = {}
        self._org_served: dict[str, int] = {}
        self._source_served: dict[tuple[str, str], int] = {}
        # Turns in kept places, apart: an org that sends only urgent calls must not count as never served.
        self._kept_served: dict[str | tuple[str, str], int] = {}
        self._turn = 0
        self._arrivals = 0

    def request(self, org: str, source: str, kind: str = "normal") -> Ticket:
        self._arrivals += 1
        ticket = Ticket(org, (org, source), kind, self._arrivals)
        # Refused before it is queued, so that a flood costs no scan of the queue.
        if self._place_for(ticket, _Held(self._held)) is None and self._list_is_full(ticket):
            return ticket
        self._queue[ticket] = None
        self._dispatch()
        return ticket

    def release(self, ticket: Ticket) -> list[Ticket]:
        """Gives a place back, or stops waiting for one. Returns who got a place."""
        if ticket in self._held:
            del self._held[ticket]
        elif ticket in self._queue:
            del self._queue[ticket]
        else:
            return []
        return self._dispatch()

    def holds(self, ticket: Ticket) -> bool:
        return ticket in self._held

    def waits(self, ticket: Ticket) -> bool:
        """False for a ticket that holds a place, and for one refused because too many of its org wait."""
        return ticket in self._queue

    def retry_after_seconds(self, org: str) -> int:
        """By how many of the org's own requests wait: what others do is not told."""
        waiting = sum(ticket.org == org for ticket in self._queue)
        return min(MAX_RETRY_AFTER_SECONDS, 1 + waiting // 4)

    def _list_is_full(self, ticket: Ticket) -> bool:
        # A source may always queue one removal, so that another source's cannot shut it out.
        if ticket.kind == "urgent" and not any(o.kind == "urgent" and o.source == ticket.source for o in self._queue):
            return False
        kinds = [other.kind for other in self._queue if other.org == ticket.org]
        ordinary = sum(kind != "urgent" for kind in kinds)
        return len(kinds) >= self.caps.waiting or (
            ticket.kind != "urgent" and ordinary >= self.caps.waiting - self.caps.urgent_waiting
        )

    def _place_for(self, ticket: Ticket, held: _Held) -> str | None:
        if ticket.kind == "urgent" and held.kept < self.caps.urgent and ticket.org not in held.kept_orgs:
            return "kept"
        free = (
            held.ordinary < self.caps.process - self.caps.urgent
            and held.orgs[ticket.org] < self.caps.org
            and held.sources[ticket.source] < self.caps.source
            and (ticket.kind != "upload" or self._upload_fits(ticket, held))
        )
        return "ordinary" if free else None

    def _upload_fits(self, ticket: Ticket, held: _Held) -> bool:
        return held.uploads < self.caps.upload and held.org_uploads[ticket.org] < self.caps.org_upload

    def _turn_of(self, ticket: Ticket) -> tuple[int, ...]:
        """The org and in it the source served longest ago, then whoever asked first."""
        return (self._org_served.get(ticket.org, 0), self._source_served.get(ticket.source, 0), ticket.arrived)

    def _next(self) -> tuple[Ticket, bool] | None:
        best: tuple[tuple[int, ...], Ticket, bool] | None = None
        held = _Held(self._held)
        for ticket in self._queue:
            place = self._place_for(ticket, held)
            if place is None:
                continue
            # Kept places are shared out among urgent calls alone, by their own turns: the org, then in it the source.
            kept = (0, self._kept_served.get(ticket.org, 0), self._kept_served.get(ticket.source, 0), ticket.arrived)
            rank = kept if place == "kept" else (1, *self._turn_of(ticket))
            if best is None or rank < best[0]:
                best = (rank, ticket, place == "kept")
        return None if best is None else (best[1], best[2])

    def _dispatch(self) -> list[Ticket]:
        granted: list[Ticket] = []
        while (found := self._next()) is not None:
            ticket, ticket.kept = found
            del self._queue[ticket]
            self._held[ticket] = None
            self._turn += 1
            # A removal in a kept place does not cost the source its turn.
            if ticket.kept:
                _remember(self._kept_served, ticket.org, self._turn)
                _remember(self._kept_served, ticket.source, self._turn)
            else:
                _remember(self._org_served, ticket.org, self._turn)
                _remember(self._source_served, ticket.source, self._turn)
            if ticket.granted is not None and not ticket.granted.done():
                ticket.granted.set_result(None)
            granted.append(ticket)
        return granted


def _remember(served: dict, key: object, turn: int) -> None:
    served.pop(key, None)
    served[key] = turn
    if len(served) > MAX_REMEMBERED:
        del served[next(iter(served))]


class PlacesBusy(Exception):
    """No place became free in time: ``server_busy``, with ``retry_after_seconds`` as ``Retry-After``."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("No place is free")
        self.retry_after_seconds = retry_after_seconds


class Places:
    def __init__(self, caps: Caps | None = None, wait_seconds: float = WAIT_SECONDS) -> None:
        self._rule = PlaceRule(caps or Caps())
        self._wait_seconds = wait_seconds

    @asynccontextmanager
    async def take(
        self, org: str, source: str, *, urgent: bool = False, upload: bool = False, wait_seconds: float | None = None,
    ) -> AsyncIterator[set[asyncio.Task]]:
        ticket = self._rule.request(org, source, "urgent" if urgent else "upload" if upload else "normal")
        work: set[asyncio.Task] = set()

        def release(_: object = None) -> None:
            if all(task.done() for task in work):
                self._rule.release(ticket)

        try:
            if not self._rule.holds(ticket):
                if not self._rule.waits(ticket):
                    raise PlacesBusy(self._rule.retry_after_seconds(org))
                ticket.granted = asyncio.get_running_loop().create_future()
                try:
                    async with asyncio.timeout(self._wait_seconds if wait_seconds is None else wait_seconds):
                        await ticket.granted
                except TimeoutError:
                    raise PlacesBusy(self._rule.retry_after_seconds(org)) from None
            yield work
        finally:
            release()
            for task in work:
                task.add_done_callback(release)
