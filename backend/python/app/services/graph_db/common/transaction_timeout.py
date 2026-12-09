"""A shorter server-side timeout for the transactions begun inside a block: a write retried after a timeout runs under it, so
a store that is still busy fails it in seconds rather than after a whole transaction timeout."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import math
from contextvars import ContextVar
from time import monotonic as _monotonic
from typing import TYPE_CHECKING, TypeVar

from app.utils.request_deadline import await_bounded

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterable, Iterator

_T = TypeVar("_T")

#: Extra client grace past a server-side query timeout, so the store's own
#: timeout error surfaces first while a stalled driver or socket is still cut.
READ_CLIENT_GRACE_SECONDS = 1.0

_limit: ContextVar[float | None] = ContextVar("graph_transaction_timeout_limit", default=None)


@contextlib.contextmanager
def transaction_timeout_limit(seconds: float) -> Iterator[None]:
    token = _limit.set(seconds)
    try:
        yield
    finally:
        _limit.reset(token)


def limited_transaction_timeout(configured: float) -> float:
    """The timeout to begin a transaction with: ``configured``, or the block's limit when that is shorter. A configured 0 means
    no timeout, so the limit applies."""
    limit = _limit.get()
    if limit is None:
        return configured
    return limit if configured <= 0 else min(configured, limit)


def timeout_to_ms(timeout: float | None) -> int | None:
    """Convert a positive timeout in seconds to milliseconds for PostgreSQL ``statement_timeout``."""
    return max(1, int(timeout * 1000)) if timeout is not None else None


def deadline_after_timeout(timeout: float | None) -> float | None:
    """Monotonic deadline for ``timeout``, raising ``TimeoutError`` immediately when already non-positive."""
    if timeout is None:
        return None
    if not math.isfinite(timeout) or timeout <= 0:
        raise TimeoutError("Graph read timeout exhausted")
    return _monotonic() + timeout


def remaining_timeout(deadline: float | None) -> float | None:
    """Seconds left until ``deadline``, raising ``TimeoutError`` once it has passed."""
    if deadline is None:
        return None
    left = deadline - _monotonic()
    if left <= 0:
        raise TimeoutError("Graph read timeout exhausted")
    return left


def close_unscheduled(awaitables: "Iterable[object]") -> None:
    """Close unstarted coroutines and cancel pending futures when a batch aborts before gathering."""
    for item in awaitables:
        if inspect.iscoroutine(item):
            item.close()
        elif isinstance(item, asyncio.Future) and not item.done():
            item.cancel()


async def run_with_read_timeout(
    coro: "Awaitable[_T]",
    timeout: float | None,
    *,
    grace: float = READ_CLIENT_GRACE_SECONDS,
    detach: bool = True,
) -> _T:
    """Await ``coro`` bounded client-side by ``timeout + grace`` when ``timeout`` is set.

    When ``detach`` is True (reads that own their database unit), cancellation
    cleanup is tracked in the background so returning at the client cutoff does
    not block on rollback or pool release. Callers running inside an explicit
    caller-owned transaction pass ``detach=False``.
    """
    if timeout is None:
        return await coro
    limit = max(0.0, timeout) + grace
    if detach:
        return await await_bounded(coro, limit, timeout_message="Graph read timed out")
    return await asyncio.wait_for(coro, timeout=limit)


def accepts_timeout(fn: object) -> bool:
    """Return True if ``fn`` can be called with a ``timeout`` keyword argument."""
    try:
        sig = inspect.signature(fn)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return "timeout" in sig.parameters or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


#: Neo4j server transaction-timeout error code prefix (matches both
#: ``TransactionTimedOut`` and ``TransactionTimedOutClientConfiguration``).
NEO4J_TRANSACTION_TIMED_OUT = "Neo.ClientError.Transaction.TransactionTimedOut"


def is_neo4j_transaction_timeout(error: BaseException) -> bool:
    """Return True when ``error`` carries a Neo4j ``TransactionTimedOut*`` status code."""
    code = getattr(error, "code", None)
    return isinstance(code, str) and code.startswith(NEO4J_TRANSACTION_TIMED_OUT)
