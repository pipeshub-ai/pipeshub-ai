"""Which recorded writes of this process may still change the source: the floor below which the copy may treat changes as settled.

A ticket holds the floor from before its keys are recorded until the write's source transaction has ended:

- while ``record`` runs it holds the lowest position the sink can still hand out (``next_seen``), since its own position is not known yet;
- once recorded, its lowest position;
- a call outside a transaction settles when it returns; a call inside one, when that transaction is committed or rolled back;
- a call that ended abnormally (cancelled, timed out, failed) may still be running on the server, so its ticket is held for ``t_write``,
  the server-side limit every write carries while capture is armed.

With no ticket the floor is ``next_seen``, never "none": a write that starts after the floor was read gets a position at or above it.
A process publishes its floor in its heartbeat row, and the copy holds back every change at or above the lowest published floor. So the
heartbeat row must be inserted before the process's first intent can commit: the copy cannot see a writer that has no row. A fresh
process (``next_seen`` 0) holds everything until it has seen a position.

Provider calls run on more than one thread (worker-thread event loops), so every method takes the lock; nothing here runs while capture
is off.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from app.services.graph_db.capture.ports import Outcome


@dataclass(eq=False)
class Ticket:
    txn: str | None
    low: int
    pending: bool = True
    held_until: float = 0.0


class Ledger:
    def __init__(self, t_write: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.t_write = t_write
        self.clock = clock
        self.next_seen = 0  # no position handed out from now on is below it
        self._tickets: set[Ticket] = set()
        self._lock = threading.Lock()

    def begin(self, txn: str | None) -> Ticket:
        with self._lock:
            ticket = Ticket(txn, self.next_seen)
            self._tickets.add(ticket)
            return ticket

    def recorded(self, ticket: Ticket, seqs: Sequence[int]) -> None:
        if seqs:
            with self._lock:
                ticket.low = min(seqs)
                self.next_seen = max(self.next_seen, max(seqs) + 1)

    def saw(self, next_position: int) -> None:
        with self._lock:
            self.next_seen = max(self.next_seen, next_position)

    def settle(self, ticket: Ticket, outcome: Outcome) -> None:
        with self._lock:
            ticket.pending = False
            if outcome == "unknown":
                ticket.held_until = max(ticket.held_until, self.clock() + self.t_write)
            if ticket.txn is None and ticket.held_until <= self.clock():
                self._tickets.discard(ticket)  # dropped now, not at the next floor read, so the set holds only live tickets

    def end_transaction(self, txn: str, outcome: Outcome) -> None:
        with self._lock:
            now = self.clock()
            for ticket in self._tickets:
                if ticket.txn == txn:
                    ticket.txn = None
                    if outcome == "unknown":
                        ticket.held_until = max(ticket.held_until, now + self.t_write)
            self._prune(now)

    def _prune(self, now: float) -> None:
        self._tickets = {t for t in self._tickets if t.pending or t.txn is not None or t.held_until > now}

    def floor(self) -> int:
        """The lowest position a write of this process may still change: its lowest live ticket, else ``next_seen``."""
        with self._lock:
            now = self.clock()
            self._prune(now)
            return min((t.low for t in self._tickets), default=self.next_seen)
