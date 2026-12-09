"""A deadline for one request, readable by anything that runs under it.

A search answers callers that stop waiting: the MCP server, for one, gives up
on a request that has not started answering within ``PIPESHUB_MCP_TIMEOUT_MS``
(60 s by default) and tells the agent PipesHub did not answer. The steps of a
search each have their own limit, and the vector search's alone is 60 s
(``VECTOR_SEARCH_RETRY_BUDGET_SECONDS``), so a slow search used to run past the
caller and never return the partial results or the clear error it would have.

A route sets the deadline with ``deadline_after``; a step that can wait long
asks ``seconds_left`` and fits its own limit inside it. The deadline lives in a
context variable, so the searches a timeline runs side by side share it, and a
caller that sets none (the chat path, indexing) keeps every limit as it was.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import math
import os
import time
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, TypeVar

from app.core.org_context import spawn_in_request

if TYPE_CHECKING:
    from collections.abc import Awaitable, Iterator

_T = TypeVar("_T")

__all__ = [
    "await_bounded",
    "deadline_after",
    "knowledge_hub_deadline_seconds",
    "search_access_deadline_seconds",
    "search_deadline_seconds",
    "seconds_left",
    "track_detached_task",
]

_DEADLINE: ContextVar[float | None] = ContextVar("request_deadline", default=None)

# Inside the MCP server's default 60 s, with room for the gateway to save the
# search and send it on.
_DEFAULT_SEARCH_DEADLINE_SECONDS = 50.0
# Share of a search reserved for resolving user access and checking hits so a
# busy graph fails fast cleanly instead of holding the whole search to its deadline.
_DEFAULT_SEARCH_ACCESS_DEADLINE_SECONDS = 15.0
# Inside the web app's 90 s request timeout (`API_TIMEOUT` in frontend/lib/api/axios-instance.ts), with room for
# the gateway to send the answer on. Past it nobody reads the listing: the browser has already shown a failure.
_DEFAULT_KNOWLEDGE_HUB_DEADLINE_SECONDS = 80.0


def _deadline_from_env(name: str, default: float) -> float | None:
    """Seconds from ``name``; ``None`` (no deadline) when it is ``0`` or less. A value that isn't a finite number
    (unreadable, ``nan``, ``inf``) gives ``default``."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return value if value > 0 else None


def search_deadline_seconds() -> float | None:
    """How long a search may take, from ``SEARCH_DEADLINE_SECONDS``."""
    return _deadline_from_env("SEARCH_DEADLINE_SECONDS", _DEFAULT_SEARCH_DEADLINE_SECONDS)


def search_access_deadline_seconds() -> float | None:
    """How long permission resolution and hit verification in a search may take, from ``SEARCH_ACCESS_DEADLINE_SECONDS``."""
    return _deadline_from_env("SEARCH_ACCESS_DEADLINE_SECONDS", _DEFAULT_SEARCH_ACCESS_DEADLINE_SECONDS)


def knowledge_hub_deadline_seconds() -> float | None:
    """How long a knowledge-hub listing may take, from ``KNOWLEDGE_HUB_DEADLINE_SECONDS``."""
    return _deadline_from_env("KNOWLEDGE_HUB_DEADLINE_SECONDS", _DEFAULT_KNOWLEDGE_HUB_DEADLINE_SECONDS)


@contextlib.contextmanager
def deadline_after(seconds: float | None) -> Iterator[None]:
    """Everything run inside has until ``seconds`` from now; ``None`` sets no
    deadline. An earlier deadline already set is kept."""
    if seconds is None:
        yield
        return
    deadline = time.monotonic() + seconds
    outer = _DEADLINE.get()
    token = _DEADLINE.set(deadline if outer is None else min(outer, deadline))
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def seconds_left() -> float | None:
    """Seconds until the current deadline (negative once it has passed), or
    ``None`` when no deadline is set."""
    deadline = _DEADLINE.get()
    return None if deadline is None else deadline - time.monotonic()


_DETACHED_TIMED_OUT_TASKS: set[asyncio.Task[Any]] = set()


def _track_detached(task: asyncio.Task[Any], pool: set[asyncio.Task[Any]]) -> None:
    pool.add(task)

    def _finish(finished: asyncio.Task[Any]) -> None:
        pool.discard(finished)
        if not finished.cancelled():
            finished.exception()

    task.add_done_callback(_finish)


def track_detached_task(
    task: asyncio.Task[Any],
    *,
    task_pool: set[asyncio.Task[Any]] | None = None,
) -> None:
    """Keep a cancelled timed-out task referenced until it finishes and retrieve any exception."""
    _track_detached(task, _DETACHED_TIMED_OUT_TASKS if task_pool is None else task_pool)


async def await_bounded(
    awaitable: "Awaitable[_T]",
    timeout: float | None,
    *,
    timeout_message: str = "Operation timed out",
    task_pool: set[asyncio.Task[Any]] | None = None,
) -> _T:
    """Await ``awaitable`` up to ``timeout`` without blocking on cancellation cleanup."""
    if timeout is None:
        return await awaitable
    if timeout <= 0.0:
        if inspect.iscoroutine(awaitable):
            awaitable.close()
        raise TimeoutError(timeout_message)
    pool = _DETACHED_TIMED_OUT_TASKS if task_pool is None else task_pool

    async def _run() -> _T:
        return await awaitable

    task = spawn_in_request(_run())
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
    except BaseException:
        if not task.done():
            task.cancel()
        _track_detached(task, pool)
        raise
    if done:
        return task.result()
    task.cancel()
    _track_detached(task, pool)
    raise TimeoutError(timeout_message)
