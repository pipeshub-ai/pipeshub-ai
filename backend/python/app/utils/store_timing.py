"""Announce how long each storage port call took: ``db.query.completed`` with ``store``, ``operation`` and, when the
store failed during it, ``error_class``.

``announce_store_calls`` is applied once per store in its factory (graph, vector,
kv), so provider code needs no per-method edits. ``operation`` is the port
method name, a set fixed by the interface.

``error_class`` is the class of what the call raised. A provider that answers a default when its database fails raises
nothing, so the database clients also say it here (:func:`note_store_failure`): such a call is a failed one too.
"""

import asyncio
import inspect
import time
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from functools import wraps
from typing import Any, TypeVar

from app import platform_events

# (task, store instance) pairs inside an outer port call. A port method calling
# another port method on the same store is timed once, as the outer operation; a
# call to a different store, or from a task it spawned, is timed on its own.
_in_call: ContextVar[frozenset] = ContextVar("pipeshub_db_in_call", default=frozenset())

# The classes of the failures the database client met during the call being timed. A holder, not a value: the client may
# run in a task whose context is a copy.
_failures: ContextVar[list[str] | None] = ContextVar("pipeshub_db_failures", default=None)

# Lifecycle and long-wait operations (connect, listeners, watches) would skew a percentile.
_UNTIMED_OPS = frozenset({"connect", "disconnect", "close", "wait_for_connection", "watch_key"})
_UNTIMED_PREFIXES = ("subscribe", "unsubscribe", "watch")

T = TypeVar("T")


def announce_store_calls(store: T, name: str) -> T:
    """Time every public coroutine method of ``store`` in place and return it.

    Wraps per instance (not via a proxy) so ``type(store)`` and ``isinstance``
    stay exact. Decided when the store is built: with nothing listening for the
    event (plug-ins are loaded before any store exists) the store is left as it is.
    """
    if not platform_events.has_listeners("db.query.completed"):
        return store
    for op in dir(type(store)):
        if op.startswith("_") or op in _UNTIMED_OPS or op.startswith(_UNTIMED_PREFIXES) or not inspect.iscoroutinefunction(
            inspect.getattr_static(type(store), op, None)
        ):
            continue
        setattr(store, op, _timed(getattr(store, op), name, op))
    return store


def note_store_failure(error_class: str) -> None:
    """Called by a database client whose call failed, with the class of the failure (``app.utils.error_class``)."""
    holder = _failures.get()
    if holder is not None:
        holder.append(error_class)


def note_store_success() -> None:
    """Called by a database client whose call succeeded: the store answers, so a failure noted before it in the same port
    call (a first try the provider repeated) does not make that call a failed one."""
    holder = _failures.get()
    if holder:
        holder.clear()


def _class_of(exc: BaseException) -> str:
    # Only a failed call pays for the import.
    from app.utils.error_class import classify_error

    return classify_error(exc)


def _timed(fn: Callable[..., Coroutine[Any, Any, Any]], store: str, op: str) -> Callable[..., Coroutine[Any, Any, Any]]:
    @wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        key = (asyncio.current_task(), id(getattr(fn, "__self__", fn)))
        active = _in_call.get()
        if key in active:
            return await fn(*args, **kwargs)
        token = _in_call.set(active | {key})
        failures: list[str] = []
        noted = _failures.set(failures)
        raised: BaseException | None = None
        start = time.perf_counter()
        try:
            return await fn(*args, **kwargs)
        except BaseException as exc:
            raised = exc
            raise
        finally:
            seconds = time.perf_counter() - start
            _failures.reset(noted)
            _in_call.reset(token)
            error_class = _class_of(raised) if raised is not None else failures[-1] if failures else None
            raised = None  # no cycle through this frame's traceback
            platform_events.emit("db.query.completed", store=store, operation=op, duration_seconds=seconds, error_class=error_class)

    return wrapper
