"""Bounded-concurrency helpers for the indexing pipeline."""

import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Awaitable, List, TypeVar, cast

from app.core.org_context import spawn_in_request
from app.utils.env_utils import env_int

if TYPE_CHECKING:
    from app.services.llm_gateway.gateway import SlotHealth
    from app.services.llm_gateway.limiter import CrossLoopSemaphore

T = TypeVar("T")

_TOO_MANY_REQUESTS = 429

# Process-wide ceiling on in-flight indexing LLM calls. Fan-out is three levels deep
# (records x tables x row batches), so without this the provider sees hundreds of
# concurrent requests. Indexing usually shares the model key with chat, so the default is
# low enough that a busy index leaves the provider's rate limit room for chat answers.
# INDEXING_LLM_MAX_CONCURRENCY sets it; MAX_CONCURRENT_INDEXING_LLM_CALLS is its older name.
DEFAULT_INDEXING_LLM_MAX_CONCURRENCY = 4
MAX_CONCURRENT_INDEXING_LLM_CALLS = env_int("INDEXING_LLM_MAX_CONCURRENCY", None, lo=1) or env_int(
    "MAX_CONCURRENT_INDEXING_LLM_CALLS", DEFAULT_INDEXING_LLM_MAX_CONCURRENCY, lo=1
)

# Per-level caps. These bound task *creation* and keep tail latency sane: a document
# finishes its tables a few at a time rather than leaving all of them 2% done.
MAX_CONCURRENT_TABLES = 15
MAX_CONCURRENT_ROW_BATCHES = 8
MAX_CONCURRENT_PAGE_BUILDS = 4

# Graph queries one fan-out (one query per record or per relation pair) runs at
# once. Each concurrent query can open a new database connection, and a burst
# wider than the server's accept backlog has its connects dropped until
# aiohttp's 30s sock_connect fails them together ("Connection timeout to host").
GRAPH_FANOUT_CONCURRENCY = 16

# Default rows per row-description call; INDEXING_TABLE_ROW_BATCH_SIZE overrides it.
TABLE_ROW_BATCH_SIZE = 50
TABLE_ROW_BATCH_SIZE_MAX = 500


_warned_bad_batch_size = False


def table_row_batch_size() -> int:
    """Rows per row-description call (``INDEXING_TABLE_ROW_BATCH_SIZE``, default 50).

    A blank or non-numeric value reads as the default, a number above 500 is clamped to 500,
    and a number below 1 (a typo that would mean one call per row) uses the default and logs a
    warning, once. Smaller batches fail less often and cost more calls, each repeating the
    table summary.
    """
    global _warned_bad_batch_size  # noqa: PLW0603
    value = env_int("INDEXING_TABLE_ROW_BATCH_SIZE", None)
    if value is None:
        return TABLE_ROW_BATCH_SIZE
    if value < 1:
        if not _warned_bad_batch_size:
            _warned_bad_batch_size = True
            logging.getLogger(__name__).warning(
                "INDEXING_TABLE_ROW_BATCH_SIZE=%d is not a positive number; using the default %d",
                value, TABLE_ROW_BATCH_SIZE,
            )
        return TABLE_ROW_BATCH_SIZE
    return min(value, TABLE_ROW_BATCH_SIZE_MAX)


def max_table_rows_for_llm() -> int:
    """Table rows per record that get an LLM-written description.

    Running total across the record's tables; rows past it get deterministic
    "column: value" text. Every table parser reads the cap from here.
    """
    return env_int("MAX_TABLE_ROWS_FOR_LLM", 1000, lo=0)

def _indexing_llm_semaphore() -> "CrossLoopSemaphore":
    """The LLM gateway's cap: one per process, shared by every event loop in it.

    A semaphore per loop multiplied the budget by the number of loops (the server
    loop and the worker loop).
    """
    # Imported here: the gateway sizes its cap from this module.
    from app.services.llm_gateway.gateway import get_llm_gateway

    return get_llm_gateway().limiter


def indexing_llm_stats() -> "SlotHealth":
    """The /health ``indexing_llm`` block: use of the cap, wait and hold time, rate-limit retries."""
    from app.services.llm_gateway.gateway import get_llm_gateway

    return get_llm_gateway().slot_stats()


def note_indexing_llm_rate_limit() -> None:
    from app.services.llm_gateway.gateway import get_llm_gateway

    get_llm_gateway().note_rate_limit_retry()


def indexing_llm_slots_remaining() -> int:
    """How many indexing LLM calls can start without waiting, process-wide.

    Used to skip the multi-turn extractor when the process is already saturated.
    """
    from app.services.llm_gateway.llm_window import process_window

    window = process_window()
    if window is not None and window.mode == "on":
        return window.remaining()
    sem = _indexing_llm_semaphore()
    return max(0, sem.limit - sem.in_use)


@asynccontextmanager
async def indexing_llm_slot(provider: str = "", credential: str = "", est_tokens: int = 0) -> AsyncGenerator[None, None]:
    """Hold a permit of the process-wide indexing LLM cap (the LLM gateway's).

    For a caller that makes its model call itself; ``LLMGateway.invoke`` takes the
    same permit and adds the breaker, the hang ceiling and rate-limit retries.
    With ``provider`` the call also takes its place in that model key's window, when calls are sized automatically.
    """
    from app.services.llm_gateway.llm_window import WindowBusy, process_window

    window = process_window() if provider else None
    if window is None:
        async with _indexing_llm_semaphore().slot():
            yield
        return
    from app.services.llm_gateway.fleet_breaker import provider_pk
    from app.services.llm_gateway.gateway import current_job_trace
    from app.utils.llm import LLMUnavailableError

    async with AsyncExitStack() as stack:
        try:
            ticket = await stack.enter_async_context(
                window.slot(
                    provider_pk(provider, credential), est_tokens, _indexing_llm_semaphore().slot,
                    later=current_job_trace() is not None,
                )
            )
        except WindowBusy as exc:
            raise LLMUnavailableError(
                f"{provider}: no room within the model's rate limit yet", retry_after=exc.retry_after, sent=False
            ) from exc
        try:
            yield
        except Exception as exc:
            ticket.throttled = getattr(exc, "status_code", None) == _TOO_MANY_REQUESTS
            raise
        ticket.succeeded = True


def _close_if_unstarted(awaitable: Awaitable[object]) -> None:
    """Close a coroutine whose task has ended, or Python reports one that never started as "never awaited".

    One that ran has finished by now, and closing it does nothing. ``asyncio.iscoroutine`` also
    knows the coroutines of compiled modules, which ``inspect.iscoroutine`` does not.
    """
    if asyncio.iscoroutine(awaitable):
        awaitable.close()


async def gather_with_concurrency(
    limit: int,
    *awaitables: Awaitable[T],
    return_exceptions: bool = False,
) -> List[T]:
    """``asyncio.gather`` with at most *limit* awaitables running at once.

    Results are in argument order, matching ``asyncio.gather``. When the call is cancelled,
    the coroutines still waiting for a slot are closed without running.
    """
    if not awaitables:
        return []

    semaphore = asyncio.Semaphore(max(1, limit))

    async def _run(awaitable: Awaitable[T]) -> T:
        async with semaphore:
            return await awaitable

    def _start(awaitable: Awaitable[T]) -> "asyncio.Task[T]":
        task = spawn_in_request(_run(awaitable))
        # A callback, not a ``finally`` in ``_run``: a task cancelled before its first step never enters ``_run``.
        task.add_done_callback(lambda _: _close_if_unstarted(awaitable))
        return task

    results = await asyncio.gather(
        *(_start(a) for a in awaitables), return_exceptions=return_exceptions
    )
    # With return_exceptions=True the caller is expected to narrow the entries itself.
    return cast(List[T], results)
