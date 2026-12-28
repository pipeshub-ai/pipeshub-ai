"""A deadline the graph stores hold every statement to, server side.

A route that answers at a fixed time (record rows answer ``unavailable`` at their deadline) stops waiting there, but a
statement it started keeps running on the store unless the store itself was told when to stop. Inside ``store_deadline``
the Neo4j and ArangoDB clients and PostgreSQL's units of work give each statement the time left
as its server-side limit, or their own limit when that is shorter. Outside one nothing changes.

Work started with ``spawn_detached`` is outside, and gets no limit from it: such work must set its own. The plans Neo4j makes behind a
refused access check do (``_kh_plan_behind_refusal``): they serve the requests that follow, not this one.
"""
from __future__ import annotations

import contextlib
import time
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

__all__ = ["limit_statements_from_here", "statement_limit", "store_deadline", "store_timeout"]

_AT: ContextVar[float | None] = ContextVar("store_deadline", default=None)
_EACH: ContextVar[float | None] = ContextVar("store_statement_limit", default=None)
# A passed deadline still sets a limit, so the store refuses the statement instead of running it with none.
_FLOOR_S = 0.001


@contextlib.contextmanager
def store_deadline(at: float) -> Iterator[None]:
    """Statements started inside end at ``at`` (a ``time.monotonic()`` instant) on the store. An earlier deadline is kept."""
    outer = _AT.get()
    token = _AT.set(at if outer is None else min(outer, at))
    try:
        yield
    finally:
        _AT.reset(token)


@contextlib.contextmanager
def statement_limit(seconds: float) -> Iterator[None]:
    """Each statement started inside gets at most ``seconds``, from its own start: for long work in many statements, which has no
    deadline as a whole."""
    token = _EACH.set(seconds)
    try:
        yield
    finally:
        _EACH.reset(token)


def limit_statements_from_here(seconds: float) -> None:
    """``statement_limit`` for the rest of this request, set by a route's dependency: the request's context ends with it."""
    _EACH.set(seconds)


def store_timeout(own: float | None) -> float | None:
    """The server-side limit in seconds for one statement: ``own`` (None: no limit of its own), the block's
    ``statement_limit``, or the time left before its deadline (at least 1 ms), whichever is shortest."""
    each = _EACH.get()
    if each is not None:
        own = each if own is None else min(own, each)
    at = _AT.get()
    if at is None:
        return own
    left = max(_FLOOR_S, at - time.monotonic())
    return left if own is None else min(own, left)
