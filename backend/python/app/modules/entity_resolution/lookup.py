"""Entity-resolution lookups that never answer "no match" for "could not look".

A vector or graph lookup that raises is retried once, then raised as
``EntityLookupUnavailableError``. Callers let it propagate: the record's
resolution is retried by redelivery (taxonomy) or by the named-entity persist
retry, and no node is created for a name whose lookup did not run.

A vector search that gave up (``VectorSearchUnavailableError``) is not retried
here: it already spent its own retry budget. A failure of the store itself (a
timeout, the store out of reach) is raised as
``EntityLookupStoreUnavailableError``, which the classify stage waits out
instead of retrying at once. A call the model gateway refused for budget is not
retried either, so the stage sees that refusal and waits for the budget.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypeVar

from app import platform_events
from app.exceptions.indexing_exceptions import (
    EntityLookupStoreUnavailableError,
    EntityLookupUnavailableError,
)
from app.services.messaging.error_classifier import is_budget_refusal
from app.services.vector_db.search_retry import VectorSearchUnavailableError
from app.utils.error_class import chain_has, retry_later
from app.utils.retry import retry_async

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable

T = TypeVar("T")

# One quick retry absorbs a blip. Under a timeout storm each attempt can last
# the store's whole timeout, so more attempts here would only multiply the load;
# a longer outage is left to the redelivery backoff.
LOOKUP_ATTEMPTS = 2
LOOKUP_RETRY_DELAY_SECONDS = 0.5


async def run_lookup(
    call: Callable[[], Awaitable[T]],
    *,
    lookup: str,
    logger: logging.Logger,
    on_failure: Callable[[], None] | None = None,
) -> T:
    """``call()``, retried; raises ``EntityLookupUnavailableError`` when every
    attempt failed, as ``EntityLookupStoreUnavailableError`` when the store
    timed out or could not be reached. ``on_failure`` runs once per failed
    attempt. Logs only the error type: a graph or vector error can echo the
    names it was asked for."""

    async def attempt() -> T:
        try:
            return await call()
        except Exception as exc:
            platform_events.emit("entity_resolution.lookup.failed", lookup=lookup, outcome="failed")
            if on_failure is not None:
                on_failure()
            logger.warning("entity lookup %s failed: %s", lookup, type(exc).__name__)
            raise

    try:
        return await retry_async(
            attempt,
            max_attempts=LOOKUP_ATTEMPTS,
            base_delay_seconds=LOOKUP_RETRY_DELAY_SECONDS,
            # A vector search that gave up has already had its own retry within its budget. A call refused for budget is
            # refused again, and the job's send allowance would turn that second try into a connection error.
            should_retry=lambda exc: not chain_has(exc, VectorSearchUnavailableError) and not is_budget_refusal(exc),
        )
    except Exception as exc:
        platform_events.emit("entity_resolution.lookup.failed", lookup=lookup, outcome="deferred")
        error = EntityLookupStoreUnavailableError if store_unavailable(exc) else EntityLookupUnavailableError
        raise error(
            f"Entity lookup '{lookup}' could not run; resolution is deferred",
            details={"lookup": lookup, "error": type(exc).__name__},
        ) from exc


def store_unavailable(exc: BaseException) -> bool:
    """Whether a lookup failed because its store timed out or was out of reach, not because of the request or a bug."""
    return chain_has(exc, VectorSearchUnavailableError) or retry_later(exc)


__all__ = [
    "LOOKUP_ATTEMPTS", "LOOKUP_RETRY_DELAY_SECONDS", "EntityLookupStoreUnavailableError", "EntityLookupUnavailableError",
    "run_lookup", "store_unavailable",
]
