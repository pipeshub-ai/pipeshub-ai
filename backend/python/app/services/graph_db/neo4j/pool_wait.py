"""How long the Neo4j client waits for a pooled connection, measured where the pool is asked and nowhere else.

The driver's ``run`` time minus the server's own start also holds a network round trip and any lateness of the event loop, so it is
not a pool wait. This times only the pool's ``acquire`` and hands each figure to a reporter (the downstream feedback in the client).
"""
from __future__ import annotations

import contextlib
import functools
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


def time_pool_acquires(driver: Any, report: Callable[[float], None]) -> bool:  # noqa: ANN401 - a neo4j AsyncDriver
    """Call ``report(seconds)`` for every connection the driver's pool hands out, with the seconds the caller waited for it.

    Contract: returns True when the pool was found and is timed; False when the driver has no pool to time (a driver of another shape),
    or one that cannot be wrapped, in which case nothing is reported and the pool wait is a missing signal. A failed or cancelled acquire reports nothing, and a
    reporter that raises never changes what the pool does.
    """
    pool = getattr(driver, "_pool", None)
    acquire: Callable[..., Awaitable[Any]] | None = getattr(pool, "acquire", None)
    if acquire is None:
        return False

    @functools.wraps(acquire)
    async def timed(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        started = time.perf_counter()
        connection = await acquire(*args, **kwargs)
        with contextlib.suppress(Exception):
            report(time.perf_counter() - started)
        return connection

    try:
        pool.acquire = timed
    except (AttributeError, TypeError):  # a pool that cannot be wrapped: the signal is missing
        return False
    return True
