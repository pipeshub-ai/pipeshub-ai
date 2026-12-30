"""asyncpg pool settings for a pooler in transaction mode."""

from __future__ import annotations

import socket
import time
from contextlib import suppress

import asyncpg

from app.core.db.errors import ConnectionLost, TooManyConnections
from app.utils import error_class

_LOST_STATES = frozenset({"57P01", "57P02", "57P03", "25P03"})
_TOO_MANY_CONNECTIONS = "53300"
PING_S = 2.0  # how long a long-idle connection may take to answer a ping before it is replaced


class PooledConnection(asyncpg.Connection):
    """A connection that never sends the client-side reset on release.

    asyncpg's pool runs ``RESET ALL; CLOSE ALL; UNLISTEN *`` when a connection is released. Behind a transaction pooler
    that statement lands on whichever server connection is free and blanks ``application_name`` there. The runtime
    keeps no session state (every setting is transaction-local), and the pooler's own server reset removes what a
    buggy caller leaves behind.
    """

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.idle_since = time.monotonic()  # when it was opened or last went back to the pool (``reset``)

    def get_reset_query(self) -> str:
        return ""

    async def reset(self, *, timeout: float | None = None) -> None:
        self.idle_since = time.monotonic()
        await super().reset(timeout=timeout)


async def went_silent(con: asyncpg.Connection, idle_s: float, left_s: float = PING_S) -> bool:
    """True for a connection idle for ``idle_s`` or more that does not answer a ``SELECT 1`` within PING_S, or within ``left_s``,
    what remains of the caller's wait for a connection (none left: True, it is not checked).

    A load balancer or NAT past its idle timeout (4 minutes by default on Azure Load Balancer) drops a flow without a reset, and
    asyncpg keeps the pool's floor (``min_size``) open however long it is idle; the unit's BEGIN would then wait the whole reply
    bound and fail. A ping that waits in the pooler's queue only costs PING_S.
    """
    since = getattr(con, "idle_since", None)  # not a float: not a PooledConnection (a test double)
    if not idle_s or not isinstance(since, float) or time.monotonic() - since < idle_s:
        return False
    try:
        if left_s <= 0:
            return True
        await con.fetchval("SELECT 1", timeout=min(PING_S, left_s))
    except Exception:  # no reply in time, or any error: the connection is not handed to the unit
        return True
    except BaseException:  # cancelled mid-ping: its reply may still come, so it is not reused (terminate frees its pool slot)
        con.terminate()
        raise
    return False


async def create_pool(
    dsn: str, *, max_size: int, statement_cache_size: int, application_name: str, reply_s: float, idle_seconds: float = 180.0,
    min_size: int = 1,
) -> asyncpg.Pool:
    """``reply_s`` bounds every operation on the pool's connections: without it, a connection that went silent (its packets
    dropped, no reset) blocks the statement forever."""
    try:
        return await asyncpg.create_pool(
            dsn=dsn,
            command_timeout=reply_s,
            min_size=min(min_size, max_size),
            max_size=max_size,
            max_inactive_connection_lifetime=idle_seconds,
            connection_class=PooledConnection,  # no reset= here: asyncpg would call _reset() instead and idle_since would stop updating
            statement_cache_size=statement_cache_size,
            # Never expire: asyncpg would arm a loop timer per statement, and a timer keeps the context it was made in. The request that
            # prepared the statement, with every record it read, then stayed in memory for those 300 s. The size bounds the cache.
            max_cached_statement_lifetime=0,
            server_settings={"application_name": application_name},
        )
    except (OSError, asyncpg.PostgresError) as e:  # the pool opens its first min_size connections here
        lost = connect_failure(e)
        if lost is None:
            raise
        raise lost from e


def end_pool_of_closed_loop(pool: asyncpg.Pool) -> None:
    """Give back every connection of a pool whose event loop is closed; never raises. Not for a loop that can still run.

    asyncpg's ``Pool.terminate()`` ends its connections one after the other, and each one first says goodbye to the server and then
    schedules its clean-up on the loop. On a closed loop that raises, so the call stops at the first connection and the rest stay
    open on the server. Each one is ended on its own here, and its socket is shut down in case it failed before the goodbye."""
    with suppress(Exception):
        pool.terminate()
    for holder in getattr(pool, "_holders", ()):
        con = getattr(holder, "_con", None)
        if con is None:
            continue
        with suppress(Exception):
            con.terminate()
        with suppress(Exception):
            con._transport.get_extra_info("socket").shutdown(socket.SHUT_RDWR)


def lost_state(state: str | None) -> bool:
    """A SQLSTATE that means the server connection is gone or cannot be had now: a connection exception (08xxx), a shutdown or
    start-up (57P01-57P03), an idle-in-transaction timeout (25P03)."""
    return state is not None and (state in _LOST_STATES or state.startswith("08"))


def connect_failure(e: Exception) -> ConnectionLost | None:
    """What a new connection that could not be opened raises: ``ConnectionLost`` for an outage (the OS refused it, or the server is
    starting, stopping or full), or None to re-raise ``e`` itself (a timeout, or a configuration refusal such as 28P01 or 3D000).
    Either is text-hidden: no statement exists to record it, and the text names the host or the database user. No statement ran, so
    a retry cannot repeat an effect; a full server (53300) is still not retried, as every attempt forks a backend on it."""
    error_class.mark_error(e, hide_text=True)
    state = getattr(e, "sqlstate", None)
    if isinstance(e, TimeoutError) or (
        isinstance(e, asyncpg.PostgresError) and not (lost_state(state) or state == _TOO_MANY_CONNECTIONS)
    ):
        return None
    lost = TooManyConnections() if state == _TOO_MANY_CONNECTIONS else ConnectionLost("cannot connect", retry_safe=True)
    error_class.mark_error(lost, hide_text=True)
    return lost
