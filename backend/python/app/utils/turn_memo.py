"""Results memoized for the length of one chat turn.

`begin_turn()` puts a fresh dict in a ContextVar at the start of a turn. Tasks
the turn spawns afterwards inherit the context, so they all see the same dict;
nothing survives into the next turn, which keeps permission answers exactly as
fresh as they were when every caller asked the graph itself.

`memo()` stores the in-flight task rather than the result, so concurrent callers
inside a turn wait on one query instead of each issuing their own.

`one_call()` and `call_memo()` do the same for the length of one tool call, for
an answer the next call must read again (what the user can reach).

`while_running()` keeps nothing: callers of one tool call that ask at the same
time wait on one lookup, and the next caller asks again.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
from contextvars import ContextVar
from dataclasses import dataclass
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
_call: ContextVar[dict[Hashable, asyncio.Task] | None] = ContextVar("pipeshub_call_memo", default=None)


def begin_turn() -> dict[Hashable, asyncio.Task]:
    tasks: dict[Hashable, asyncio.Task] = {}
    _turn.set(tasks)
    return tasks


def in_turn() -> bool:
    return _turn.get() is not None


async def end_turn(tasks: dict[Hashable, asyncio.Task]) -> None:
    """Cancel lookups still running, so a closed stream does not leave a graph query holding a connection, and let go of the
    answers: a connection or timer made during the turn keeps the turn's context, and through it this dict, for as long as it
    lives."""
    pending = [t for t in tasks.values() if not t.done()]
    tasks.clear()
    for t in pending:
        t.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def memo(key: Hashable, compute: Callable[[], Awaitable[Any]]) -> Any:  # noqa: ANN401
    return await _once(_turn.get(), key, compute)


@contextlib.contextmanager
def one_call() -> Iterator[None]:
    """One tool call for ``call_memo``. A call made inside another shares the outer one's answers."""
    if _call.get() is not None:
        yield
        return
    tasks: dict[Hashable, asyncio.Task] = {}
    token = _call.set(tasks)
    try:
        yield
    finally:
        _call.reset(token)
        for task in tasks.values():
            if not task.done():
                task.cancel()
        # Work the call left running still holds this dict: what it asks next is read again.
        tasks.clear()


async def call_memo(key: Hashable, compute: Callable[[], Awaitable[Any]]) -> Any:  # noqa: ANN401
    """``memo`` for the length of one tool call (``one_call``); outside one, every caller reads for itself."""
    return await _once(_call.get(), key, compute)


async def _once(
    cache: dict[Hashable, asyncio.Task] | None, key: Hashable, compute: Callable[[], Awaitable[Any]],
) -> Any:  # noqa: ANN401
    if cache is None:
        return await compute()
    task = cache.get(key)
    if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
        task = asyncio.ensure_future(compute())
        cache[key] = task
    # shield: one caller's cancellation must not cancel the query for the rest.
    return await asyncio.shield(task)


@dataclass
class _Running:
    task: asyncio.Task
    waiters: int = 0


_running: dict[tuple[int, asyncio.AbstractEventLoop, Hashable], _Running] = {}


async def while_running(key: Hashable, compute: Callable[[], Coroutine[Any, Any, Any]]) -> Any:  # noqa: ANN401
    """``compute()``, shared by the callers of one tool call that ask for ``key`` while it runs.

    Outside one, every caller asks for itself, in a chat turn too: nobody gets an answer that another one began to read
    before a change they come after. A caller that is cancelled leaves the lookup to the others; the last one ends it.
    """
    scope = _call.get()
    if scope is None:
        return await compute()
    # The scope's id is its own while an entry stands: the callers waiting on it hold the scope. A lookup can be waited
    # for only on the loop it runs on.
    entry_key = (id(scope), asyncio.get_running_loop(), key)
    entry = _running.get(entry_key)
    if entry is None or entry.task.done():
        entry = _running[entry_key] = _Running(spawn_in_request(compute()))
    entry.waiters += 1
    try:
        return await asyncio.shield(entry.task)
    finally:
        entry.waiters -= 1
        if not entry.waiters:
            entry.task.cancel()  # does nothing to a finished one
            if _running.get(entry_key) is entry:
                del _running[entry_key]


class _NotKept(Exception):
    def __init__(self, answer: Any) -> None:  # noqa: ANN401
        self.answer = answer


async def memo_if(key: Hashable, compute: Callable[[], Awaitable[Any]], keep: Callable[[Any], bool]) -> Any:  # noqa: ANN401
    """``memo`` for an answer that is only worth keeping sometimes: one ``keep`` refuses goes to the callers waiting on it and is asked again next time."""
    async def answer() -> Any:  # noqa: ANN401
        got = await compute()
        if not keep(got):
            raise _NotKept(got)
        return got
    try:
        return await memo(key, answer)
    except _NotKept as e:
        return e.answer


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
    batches = {task: await asyncio.shield(task) for task in dict.fromkeys(owner.values())}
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
