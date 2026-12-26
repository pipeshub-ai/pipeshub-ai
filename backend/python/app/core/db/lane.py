"""Read units hand their open transaction on instead of closing it.

A chat turn opens well over a hundred short read units one after another. Ending each with ``COMMIT`` and a return to the pool, and starting the
next with a connection from the pool and ``BEGIN``, costs two round trips and two pool operations around, mostly, one statement. So a read unit
that ended well leaves its transaction open for a moment, and the next unit takes the connection over:

- a unit that would start exactly the same transaction (the same ``BEGIN`` text: isolation, org, role, request id, limits, plan mode) goes on in
  it. Only ``READ COMMITTED`` transactions are shared so: every statement in one has a snapshot of its own, so it reads what it would read in a new
  transaction. A transaction in which something was changed (:func:`app.core.db.uow._leaves_something`) is not shared. Only ``now()`` is older,
  by at most ``KEEP_S`` and the unit that ran in it;
- any other unit ends it in the message that begins its own (``COMMIT; BEGIN ...``), so the ``COMMIT`` costs no round trip;
- units that wait for a connection get it directly, in the order they came.

A transaction nobody takes over is committed after ``LINGER_S``: soon, because it holds one of the pooler's server connections, which other
processes may be waiting for. While the event loop is behind, the units that would take it over have not had their turn yet: it waits for them, up
to ``BUSY_LINGER_S``, as ending it sooner only makes them open another one. However busy the process is, a connection is given back to the pool, and
its server connection to the pooler, at the first end of a unit later than ``KEEP_S`` after it was taken.

One lane for the main pool, used from the event loop that started the database only, and only in the query service: the other services read less
often, and some share a login that has two server connections.
"""

from __future__ import annotations

import asyncio
from collections import deque
from typing import TYPE_CHECKING

import asyncpg

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

LINGER_S = 0.002
BUSY_LINGER_S = 0.02
KEEP_S = 0.25


def connection_closed(con: asyncpg.Connection) -> bool:
    """True when the connection is closed, or asyncpg already took it back into the pool because it died."""
    try:
        return con.is_closed()
    except asyncpg.InterfaceError:
        return True


class Held:
    """A connection out of the pool. ``start``: the ``BEGIN`` text of the open transaction another unit may go on in (None: none may).
    ``open``: a finished unit's transaction is still open on it, since ``ended``."""

    __slots__ = ("con", "start", "open", "taken", "ended", "timer")

    def __init__(self, con: asyncpg.Connection, taken: float) -> None:
        self.con, self.taken, self.ended = con, taken, taken
        self.start: str | None = None
        self.open = False
        self.timer: asyncio.TimerHandle | None = None


class Lane:
    """The connections of one pool as units take them (:meth:`take`), hand them on (:meth:`give`) or have given them back (:meth:`freed`)."""

    def __init__(self, pool: asyncpg.Pool, end: Callable[[asyncpg.Connection], None],
                 acquire: Callable[[float], Awaitable[asyncpg.Connection]]) -> None:
        self._pool, self._end = pool, end      # end: COMMIT and give the connection back to the pool, without waiting
        self._acquire = acquire      # a live connection of the pool within that many seconds, else TimeoutError
        self._loop = asyncio.get_running_loop()
        self._out = 0      # connections out of the pool, and those a unit is asking it for
        self._idle: list[Held] = []      # finished, their transactions open, the oldest first
        self._waiting: deque[asyncio.Future[Held | None]] = deque()      # each gets a connection, or None: it may ask the pool for one

    async def take(self, start: str | None, timeout: float) -> Held:
        """A connection within ``timeout`` seconds (else ``TimeoutError``): with an open transaction that began with ``start`` when there is one,
        else any that a finished unit left, else one from the pool."""
        idle = self._idle
        while idle:
            at = next((i for i in range(len(idle) - 1, -1, -1) if idle[i].start == start), 0) if start is not None else 0
            held = idle.pop(at)
            held.timer.cancel()  # type: ignore[union-attr]
            if not connection_closed(held.con):
                return held
            self._end(held.con)
        deadline = self._loop.time() + timeout
        if not self._waiting and self._out < self._pool.get_max_size():
            self._out += 1
        else:
            fut: asyncio.Future[Held | None] = self._loop.create_future()
            self._waiting.append(fut)
            try:
                async with asyncio.timeout_at(deadline):
                    held = await fut
            except BaseException:
                if fut.done() and not fut.cancelled():      # it came as the wait ended: the next in line gets it
                    self._pass(fut.result())
                raise
            if held is not None:
                if not connection_closed(held.con):
                    return held
                self._end(held.con)      # it died on its way here
                self._out += 1
        try:
            con = await self._acquire(max(0.001, deadline - self._loop.time()))
        except BaseException:
            self.freed()
            raise
        return Held(con, self._loop.time())

    def give(self, held: Held, start: str | None) -> None:
        """A read unit ended well on ``held``, whose transaction is still open; ``start`` as in :class:`Held`."""
        held.start, held.open, held.ended = start, True, self._loop.time()
        if held.ended - held.taken > KEEP_S or connection_closed(held.con):
            self._end(held.con)
        else:
            self._pass(held)

    def _pass(self, held: Held | None) -> None:
        while self._waiting:
            fut = self._waiting.popleft()
            if not fut.done():
                fut.set_result(held)
                return
        if held is None:
            self._out -= 1
        else:
            held.timer = self._loop.call_later(LINGER_S, self._expire, held)
            self._idle.append(held)

    def _expire(self, held: Held) -> None:
        now = self._loop.time()
        if now - held.timer.when() > LINGER_S and now - held.ended < BUSY_LINGER_S:  # type: ignore[union-attr]  # the event loop is behind
            held.timer = self._loop.call_later(LINGER_S, self._expire, held)
            return
        self._idle.remove(held)
        self._end(held.con)

    def freed(self) -> None:
        """A connection is back in the pool, or did not come out of it: the first unit that waits here may ask for one."""
        self._pass(None)

    def close(self) -> None:
        """End every transaction left open (their connections go back to the pool); units that wait here go and ask the pool, which knows it closes."""
        while self._idle:
            held = self._idle.pop()
            held.timer.cancel()  # type: ignore[union-attr]
            self._end(held.con)
        while self._waiting:
            self._pass(None)
