"""A shorter server-side timeout for the transactions begun inside a block: a write retried after a timeout runs under it, so
a store that is still busy fails it in seconds rather than after a whole transaction timeout."""
from __future__ import annotations

import contextlib
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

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
