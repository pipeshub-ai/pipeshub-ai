"""One bounded retry for a vector search that hit a transient store error.

Lives behind ``IVectorDBService`` so every provider gets it; which errors count
as transient is each provider's call (``transient_search_error``), plus the
builtin timeout and connection errors every client can surface.

The retry is bounded by time, not just by count. A search that failed fast (a
dropped connection) gets a full second attempt; one that failed after a long
timeout gets only what is left of the budget, and none at all when too little
is left, so a retry never takes a search much past ``budget_seconds``.

The budget bounds the whole search. The store clients' own timeouts default
to 300 s, which would use up any budget before a retry could start, so the
first attempt is cut off early enough to leave room for one
(``_first_attempt_seconds``). A healthy search answers in well under a second;
one still running near the budget is the store failing, not a slow answer.

An indexing search (``traffic.VectorLane.INDEXING``) is not retried after a
timeout: the record can wait for its next attempt, and asking again only adds
to the load that slowed the store.

A request with a deadline of its own (``app/utils/request_deadline``) cuts the
budget further, so a search fails here early enough to answer its caller: with
results from the collections that did answer, or a clear error, rather than
nothing at all once the caller has stopped waiting.
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import TYPE_CHECKING

from app import platform_events
from app.core.db.errors import TooManyConnections
from app.modules.retrieval import degraded_notice
from app.services.vector_db.models import SearchFailureKind
from app.services.vector_db.traffic import VectorLane, lane_of, transient_failure_kind
from app.utils.error_class import OUR_BUGS, retry_later
from app.utils.request_deadline import deadline_after, seconds_left
from app.utils.retry import retry_async
from app.utils.stage_timer import span

if TYPE_CHECKING:
    import logging

    from app.services.vector_db.interface.vector_db import IVectorDBService
    from app.services.vector_db.models import HybridSearchRequest, SearchResult


def _budget_from_env() -> float:
    raw = os.getenv("VECTOR_SEARCH_RETRY_BUDGET_SECONDS", "60")
    try:
        return max(1.0, float(raw))
    except (TypeError, ValueError):
        return 60.0


# Both attempts together. Sized to the latency a chat turn already tolerates
# when a search waits out a store timeout; raise it for a store that is slow
# when healthy.
SEARCH_RETRY_BUDGET_SECONDS = _budget_from_env()
# Below this a second attempt against a store that just timed out is not worth
# the load it adds.
MIN_RETRY_SECONDS = 5.0
_RETRY_DELAY_SECONDS = 0.25
# A cut-off attempt ends late: the client has to unwind the cancelled call, and
# a busy event loop resumes it later still. Without room for that, the lateness
# comes out of the retry's minimum and the retry is refused.
_CUT_OFF_MARGIN_SECONDS = 2.0


def _reserve_from_env() -> float:
    raw = os.getenv("SEARCH_DEADLINE_RESERVE_SECONDS", "10")
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return 10.0


# Under a request deadline (``app/utils/request_deadline``), what the vector
# search leaves for the rest of the search: checking access to the hits,
# fetching their records and content, and the reply.
DEADLINE_RESERVE_SECONDS = _reserve_from_env()
# A vector search with less than this left would only add load to a store that
# is already slow; it fails at once instead, as a timeout.
MIN_DEADLINE_BUDGET_SECONDS = 1.0


def _first_attempt_seconds(budget: float, late_cut_off: float = _CUT_OFF_MARGIN_SECONDS) -> float:
    """How long the first attempt may run: the budget less room for a retry and
    for a late cut-off, unless the budget is too small to hold both attempts.
    ``late_cut_off`` is 0 for a search whose cut-off is not retried.

    A budget that only just holds both gets as much of the margin as it can
    spare without making the first attempt shorter than the retry's reserve."""
    reserve = MIN_RETRY_SECONDS + _RETRY_DELAY_SECONDS
    spare = budget - 2 * reserve
    if spare < 0:
        return budget
    return budget - reserve - min(late_cut_off, spare)


class VectorSearchUnavailableError(Exception):
    """The vector store could not answer a search, after the retry if one ran.

    ``started`` is False when the store was never asked: the request's deadline
    had too little left, so the time went to an earlier step (the query
    embedding), not to the store. ``budget_seconds`` is the time the search was
    given, after the cut to fit that deadline.
    """

    def __init__(
        self,
        kind: SearchFailureKind,
        collection_name: str,
        *,
        budget_seconds: float | None = None,
        started: bool = True,
    ) -> None:
        super().__init__(f"vector search on '{collection_name}' failed: {kind.value}")
        self.kind = kind
        self.collection_name = collection_name
        self.budget_seconds = budget_seconds
        self.started = started


def classify_search_error(
    service: "IVectorDBService", error: BaseException,
) -> SearchFailureKind | None:
    if isinstance(error, VectorSearchUnavailableError):
        return error.kind
    return transient_failure_kind(service, error)


def store_unavailable(service: "IVectorDBService", error: BaseException) -> SearchFailureKind | None:
    """Whether ``error``, or one it was raised from, is a store timing out or out of reach rather than a fault of ours.

    The vector client's own errors are read by the provider (``transient_search_error``) on any call, not only a search:
    a gRPC deadline on a payload write is the same outage. Anything else (the graph, a socket) is read by ``retry_later``.
    The walk stops at a programming error, so a bug raised while handling an outage is still a bug.
    """
    seen: set[int] = set()
    link: BaseException | None = error
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        if isinstance(link, OUR_BUGS):
            return None
        kind = classify_search_error(service, link)
        if kind is not None:
            return kind
        link = link.__cause__ or (None if link.__suppress_context__ else link.__context__)
    return SearchFailureKind.UNAVAILABLE if retry_later(error) else None


async def query_nearest_points_with_retry(
    service: "IVectorDBService",
    collection_name: str,
    requests: list["HybridSearchRequest"],
    *,
    logger: "logging.Logger",
    budget_seconds: float | None = None,
) -> list[list["SearchResult"]]:
    """``service.query_nearest_points``, retried once on a transient error.

    Raises ``VectorSearchUnavailableError`` when the store still cannot answer
    (or there was no time to ask again); any other error propagates unchanged.

    Under a request deadline the budget is cut to what the deadline leaves after
    ``DEADLINE_RESERVE_SECONDS``, so the search can still answer its caller.
    With too little left, it fails at once as a timeout.
    """
    budget = SEARCH_RETRY_BUDGET_SECONDS if budget_seconds is None else budget_seconds
    left = seconds_left()
    if left is not None:
        fitted = min(budget, left - DEADLINE_RESERVE_SECONDS)
        if fitted < MIN_DEADLINE_BUDGET_SECONDS:
            logger.warning(
                "Vector search on '%s' not started: %.1fs left before the request's deadline",
                collection_name, left,
            )
            raise VectorSearchUnavailableError(
                SearchFailureKind.TIMEOUT, collection_name, budget_seconds=max(0.0, fitted), started=False,
            )
        budget = fitted
    with span("vector"):
        return await _query_with_retry(service, collection_name, requests, logger=logger, budget=budget)


async def _query_with_retry(
    service: "IVectorDBService",
    collection_name: str,
    requests: list["HybridSearchRequest"],
    *,
    logger: "logging.Logger",
    budget: float,
) -> list[list["SearchResult"]]:
    started = time.monotonic()
    deadline = started + budget
    attempts = 0
    indexing = lane_of(service) is VectorLane.INDEXING
    # An indexing search is not asked again after a cut-off, so its answer is waited for instead of leaving room for one.
    first_attempt = _first_attempt_seconds(budget, 0.0 if indexing else _CUT_OFF_MARGIN_SECONDS)

    async def _attempt() -> list[list["SearchResult"]]:
        nonlocal attempts
        attempts += 1
        until = started + first_attempt if attempts == 1 else deadline
        # an attempt that is cut off or fails says nothing about the answer: only the one that answered reports what its store noted
        # The attempt's end is the deadline the store reads (seconds_left), so a store that bounds its query by it answers, flagged as
        # partial if it must, before wait_for gives up on it.
        with degraded_notice.held() as noted, deadline_after(max(0.0, until - time.monotonic())):
            call = service.query_nearest_points(collection_name=collection_name, requests=requests)
            results = await asyncio.wait_for(call, timeout=max(0.0, until - time.monotonic()))
        for reason in noted:
            degraded_notice.note(reason)
        return results

    def _should_retry(error: Exception) -> bool:
        # A full PostgreSQL (53300) is unavailable but not retried: another attempt forks a backend on it. Other connection
        # losses are retried, as a read search can always run again.
        kind = classify_search_error(service, error)
        if kind is None or isinstance(error, TooManyConnections):
            return False
        # An indexing search can wait for the record's next attempt; asking a store that just timed out again only
        # adds to the load that slowed it, and the governor is already narrowing indexing for it.
        if kind is SearchFailureKind.TIMEOUT and indexing:
            platform_events.emit("vector_search.retried", provider=_provider_name(service), outcome="skipped_indexing")
            return False
        if deadline - time.monotonic() < MIN_RETRY_SECONDS:
            platform_events.emit("vector_search.retried", provider=_provider_name(service), outcome="skipped_budget")
            logger.warning(
                "Vector search on '%s' failed after %.1fs; no time left in the %.0fs budget to retry",
                collection_name, budget - (deadline - time.monotonic()), budget,
            )
            return False
        return True

    try:
        results = await retry_async(
            _attempt,
            max_attempts=2,
            base_delay_seconds=_RETRY_DELAY_SECONDS,
            logger=logger,
            description=f"vector search on '{collection_name}'",
            should_retry=_should_retry,
        )
    except Exception as error:
        kind = classify_search_error(service, error)
        if attempts > 1:
            platform_events.emit("vector_search.retried", provider=_provider_name(service), outcome="failed")
        if kind is None:
            raise
        raise VectorSearchUnavailableError(kind, collection_name, budget_seconds=budget) from error
    if attempts > 1:
        platform_events.emit("vector_search.retried", provider=_provider_name(service), outcome="recovered")
        logger.warning("Vector search on '%s' recovered on retry", collection_name)
    return results


def _provider_name(service: "IVectorDBService") -> str:
    name = service.get_service_name()
    return name if isinstance(name, str) else "unknown"
