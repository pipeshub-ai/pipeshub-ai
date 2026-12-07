"""Results memoized for the length of one chat turn.

`begin_turn()` puts a fresh dict in a ContextVar at the start of a turn. Tasks
the turn spawns afterwards inherit the context, so they all see the same dict;
nothing survives into the next turn, which keeps permission answers exactly as
fresh as they were when every caller asked the graph itself.

`memo()` stores the in-flight task rather than the result, so concurrent callers
inside a turn wait on one query instead of each issuing their own.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import weakref
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, ParamSpec

from app.core.org_context import spawn_in_request

if TYPE_CHECKING:
    from collections.abc import (
        AsyncGenerator,
        Awaitable,
        Callable,
        Coroutine,
        Hashable,
        Iterable,
        Iterator,
        Mapping,
    )

P = ParamSpec("P")

_turn: ContextVar[dict[Hashable, asyncio.Task] | None] = ContextVar("pipeshub_turn_memo", default=None)
_optional: ContextVar[bool] = ContextVar("pipeshub_turn_memo_optional", default=False)
_shield = asyncio.shield
_OPTIONAL_TASKS: weakref.WeakSet[asyncio.Task[Any]] = weakref.WeakSet()
_DETACHED_TURN_TASKS: set[asyncio.Task[Any]] = set()


def _finish_detached_turn_task(task: asyncio.Task[Any]) -> None:
    _DETACHED_TURN_TASKS.discard(task)
    if not task.cancelled():
        task.exception()


@contextlib.contextmanager
def optional_turn_lookups() -> Iterator[None]:
    """Mark in-turn memoized lookups started in this block as optional so ``end_turn`` cancels them without waiting for cleanup."""
    token = _optional.set(True)
    try:
        yield
    finally:
        _optional.reset(token)


def begin_turn() -> dict[Hashable, asyncio.Task]:
    tasks: dict[Hashable, asyncio.Task] = {}
    _turn.set(tasks)
    return tasks


def in_turn() -> bool:
    return _turn.get() is not None


async def end_turn(tasks: dict[Hashable, asyncio.Task]) -> None:
    """Cancel lookups still running; join required lookups and detach optional cleanup."""
    pending = [t for t in list(tasks.values()) if not t.done()]
    required_pending: list[asyncio.Task[Any]] = []
    for t in pending:
        t.cancel()
        if t in _OPTIONAL_TASKS:
            _DETACHED_TURN_TASKS.add(t)
            t.add_done_callback(_finish_detached_turn_task)
        else:
            required_pending.append(t)
    await asyncio.gather(*required_pending, return_exceptions=True)


async def memo(key: Hashable, compute: Callable[[], Awaitable[Any]]) -> Any:  # noqa: ANN401
    cache = _turn.get()
    if cache is None:
        return await compute()
    task = cache.get(key)
    if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
        task = asyncio.ensure_future(compute())
        if _optional.get():
            _OPTIONAL_TASKS.add(task)
        cache[key] = task
    # shield: one caller's cancellation must not cancel the query for the rest.
    return await _shield(task)


async def memo_timeout_isolated(
    shared_key: Hashable,
    timeout: float | None,
    compute: Callable[[], Awaitable[Any]],
) -> Any:  # noqa: ANN401
    """Isolate pending tasks by timeout budget while sharing one completed result."""
    cache = _turn.get()
    if cache is None:
        return await compute()
    done_task = cache.get(shared_key)
    if done_task is not None and done_task.done() and not done_task.cancelled() and done_task.exception() is None:
        return done_task.result()

    is_optional = _optional.get()
    inflight_key = (shared_key, timeout, is_optional)
    task = cache.get(inflight_key)
    if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
        async def _run() -> Any:  # noqa: ANN401
            return await compute()

        task = spawn_in_request(_run())
        if is_optional:
            _OPTIONAL_TASKS.add(task)
        cache[inflight_key] = task

        def _on_done(finished: asyncio.Task[Any]) -> None:
            if cache.get(inflight_key) is finished:
                del cache[inflight_key]
            if not finished.cancelled() and finished.exception() is None:
                cache.setdefault(shared_key, finished)
                _OPTIONAL_TASKS.discard(finished)

        task.add_done_callback(_on_done)
    return await _shield(task)


async def memo_each(
    namespace: Hashable,
    keys: Iterable[Hashable],
    compute: Callable[[list[Hashable]], Coroutine[Any, Any, Mapping[Hashable, Any]]],
) -> dict[Hashable, Any]:
    """``{key: value}`` for *keys*, each looked up once per turn.

    Keys nobody in the turn has asked about go to one ``compute(missing)``;
    keys another caller's batch is fetching wait on that batch. A key the
    batch leaves out maps to None. A failed batch raises to its callers and
    is asked again next time.
    """
    wanted = list(dict.fromkeys(keys))
    cache = _turn.get()
    if cache is None:
        found = await compute(wanted)
        return {k: found.get(k) for k in wanted}
    owner: dict[Hashable, asyncio.Task] = {}
    missing = []
    for k in wanted:
        task = cache.get((namespace, k))
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            missing.append(k)
        else:
            owner[k] = task
    if missing:
        task = spawn_in_request(compute(missing))
        for k in missing:
            cache[(namespace, k)] = owner[k] = task
    batches = {task: await _shield(task) for task in dict.fromkeys(owner.values())}
    return {k: batches[owner[k]].get(k) for k in wanted}


def per_turn_lookups(stream: Callable[P, AsyncGenerator[str, None]]) -> Callable[P, AsyncGenerator[str, None]]:
    """Give each run of a streaming turn its own memo, and end the lookups it left running.

    The inner stream is closed first, so a live turn is not cut off; closing the
    outer stream at any point, setup included, still reaches the cleanup.
    """

    @functools.wraps(stream)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> AsyncGenerator[str, None]:
        lookups = begin_turn()
        try:
            async with contextlib.aclosing(stream(*args, **kwargs)) as chunks:
                async for chunk in chunks:
                    yield chunk
        finally:
            await end_turn(lookups)

    return wrapper
