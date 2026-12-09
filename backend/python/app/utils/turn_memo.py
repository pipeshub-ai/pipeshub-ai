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
import inspect
import math
import time
import weakref
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, ParamSpec

from app.core.org_context import spawn_in_request
from app.services.graph_db.common.transaction_timeout import (
    is_neo4j_transaction_timeout,
)
from app.utils.request_deadline import await_bounded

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
_monotonic = time.monotonic
_OPTIONAL_TASKS: weakref.WeakSet[asyncio.Task[Any]] = weakref.WeakSet()
_TASK_DEADLINES: weakref.WeakKeyDictionary[asyncio.Task[Any], float | None] = weakref.WeakKeyDictionary()
_DETACHED_TURN_TASKS: set[asyncio.Task[Any]] = set()


def _is_timeout_failure(exc: BaseException) -> bool:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, TimeoutError) or is_neo4j_transaction_timeout(current):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _call_compute(compute: Callable[..., Awaitable[Any]], remaining: float | None) -> Awaitable[Any]:
    try:
        params = inspect.signature(compute).parameters
    except (TypeError, ValueError):
        return compute()
    if any(
        p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for p in params.values()
    ):
        return compute(remaining)
    return compute()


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
    compute: Callable[..., Awaitable[Any]],
) -> Any:  # noqa: ANN401
    """Coordinate in-flight reads without letting a shorter cutoff starve longer-budget callers.

    Optional reads (inside ``optional_turn_lookups()``) stay separate from required reads, and
    timed reads stay separate from untimed reads so a finite timeout never blocks an untimed
    caller. Compatible concurrent required reads share one in-flight task regardless of small
    timeout jitter; each waiter bounds its wait by its own remaining budget and retries with
    its own remaining timeout if a shared read fails due to an earlier cutoff while budget
    remains. Completed results are reused across all callers under ``shared_key``.
    """
    cache = _turn.get()
    if cache is None:
        return await _call_compute(compute, timeout)
    done_task = cache.get(shared_key)
    if done_task is not None and done_task.done() and not done_task.cancelled() and done_task.exception() is None:
        return done_task.result()

    my_deadline: float | None = None
    if timeout is not None:
        if not math.isfinite(timeout) or timeout <= 0.0:
            raise TimeoutError("Memoized read timeout exhausted")
        my_deadline = _monotonic() + timeout

    is_optional = _optional.get()
    inflight_key = (shared_key, is_optional, timeout is not None)

    while True:
        done_task = cache.get(shared_key)
        if done_task is not None and done_task.done() and not done_task.cancelled() and done_task.exception() is None:
            return done_task.result()

        task = cache.get(inflight_key)
        started_by_me = False
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            if my_deadline is not None and (my_deadline - _monotonic()) <= 0.0:
                raise TimeoutError("Memoized read timeout exhausted")

            async def _run(deadline_at: float | None = my_deadline) -> Any:  # noqa: ANN401
                if deadline_at is None:
                    return await _call_compute(compute, None)
                limit = deadline_at - _monotonic()
                if limit <= 0.0:
                    raise TimeoutError("Memoized read timeout exhausted")
                return await await_bounded(
                    _call_compute(compute, limit),
                    limit,
                    timeout_message="Memoized read timeout exhausted",
                )

            task = spawn_in_request(_run())
            _TASK_DEADLINES[task] = my_deadline
            if is_optional:
                _OPTIONAL_TASKS.add(task)
            cache[inflight_key] = task
            started_by_me = True

            def _on_done(finished: asyncio.Task[Any]) -> None:
                if cache.get(inflight_key) is finished:
                    del cache[inflight_key]
                if not finished.cancelled() and finished.exception() is None:
                    cache.setdefault(shared_key, finished)
                    _OPTIONAL_TASKS.discard(finished)

            task.add_done_callback(_on_done)

        owner_deadline = _TASK_DEADLINES.get(task)
        has_longer_budget = (
            not started_by_me
            and owner_deadline is not None
            and (my_deadline is None or my_deadline > owner_deadline)
        )
        try:
            if my_deadline is not None:
                own_left = my_deadline - _monotonic()
                if own_left <= 0.0:
                    raise TimeoutError("Memoized read timeout exhausted")
            else:
                own_left = None
            if has_longer_budget:
                owner_left = owner_deadline - _monotonic()
                if owner_left <= 0.0:
                    if cache.get(inflight_key) is task:
                        del cache[inflight_key]
                    continue
                wait_s = owner_left if own_left is None else min(own_left, owner_left)
                return await asyncio.wait_for(_shield(task), timeout=wait_s)
            if own_left is None:
                return await _shield(task)
            return await asyncio.wait_for(_shield(task), timeout=own_left)
        except Exception as exc:
            if (
                has_longer_budget
                and _is_timeout_failure(exc)
                and (my_deadline is None or my_deadline > _monotonic())
            ):
                if cache.get(inflight_key) is task:
                    del cache[inflight_key]
                continue
            raise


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
