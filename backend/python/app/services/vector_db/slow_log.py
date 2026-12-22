"""``db.query.slow`` for the vector store: one record per governed call that took longer than its kind may.

The graph and document clients write this record through ``app/utils/db_query_log.py``; a vector store has no statement,
so the record describes the call: the provider method (``op``), the collection, the fields its filter names and how
much was asked for. Never a value: a filter is written as the names of its fields, a list as its length, a vector not
at all. ``fingerprint`` is the same for every call of one shape, so slow calls can be counted by what they ask.

A search may take ``VECTOR_SLOW_SEARCH_MS`` (default 1000) and a write ``VECTOR_SLOW_WRITE_MS`` (default 2000); ``0``
turns that kind off. The time is the store call alone (the wait for a lane permit is not in it), and ``loop_held_ms``
says how much of it the event loop was held by other work.
"""

from __future__ import annotations

import inspect
import logging
import os
import re
import sys
import time
from collections.abc import Mapping, Sized
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from app.services.vector_db.models import FilterExpression
from app.utils.db_query_log import (
    _first_outside,
    slow_query_level,
    statement_fingerprint,
    statement_shown,
)
from app.utils.logging_fields import event_fields
from app.utils.loop_lag_monitor import loop_held_seconds

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

SEARCH_ENV, DEFAULT_SEARCH_MS = "VECTOR_SLOW_SEARCH_MS", 1000
WRITE_ENV, DEFAULT_WRITE_MS = "VECTOR_SLOW_WRITE_MS", 2000
_WRITE_PREFIXES = ("upsert_", "delete_", "set_", "overwrite_", "update_", "swap_", "flush_")
# Arguments whose number is a size asked for, not an id.
_SIZE_ARGUMENTS = frozenset({"limit", "offset", "max_values", "min_should_match", "batch_size", "top_k"})
_SKIP = ("app.services.vector_db",)
_ID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|[0-9a-fA-F]{16,}|[0-9]{5,}")


def _threshold_ms(op: str) -> int:
    name, default = (WRITE_ENV, DEFAULT_WRITE_MS) if op.startswith(_WRITE_PREFIXES) else (SEARCH_ENV, DEFAULT_SEARCH_MS)
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value >= 0 else default


@lru_cache(maxsize=256)
def _signature(fn: Callable[..., Any]) -> inspect.Signature | None:
    try:
        return inspect.signature(fn)
    except (TypeError, ValueError):
        return None


def _filter_shape(expression: FilterExpression) -> str:
    """``must(a,b[]) should(c)``: the fields each clause names, a ``[]`` after one matched against a list of values."""
    parts = []
    for clause in ("must", "should", "must_not"):
        keys = sorted({_ID.sub("?", str(c.key)) + ("[]" if c.values is not None else "") for c in getattr(expression, clause, None) or []})
        if keys:
            parts.append(f"{clause}({','.join(keys)})")
    return " ".join(parts)


def describe_call(fn: Callable[..., Any], op: str, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> dict[str, object]:
    """What a call asked for, without a value: ``collection``, ``statement`` (the op and its filter's fields),
    ``fingerprint``, and one ``arg_<name>`` per flag, size and list length (``arg_<name>_limit``: the largest ``limit`` of a batch)."""
    signature = _signature(fn)
    named: dict[str, Any] = dict(kwargs)
    if signature is not None:
        try:
            bound = signature.bind_partial(*args, **kwargs)
        except TypeError:
            bound = None
        if bound is not None:
            named = {}
            for name, value in bound.arguments.items():
                kind = signature.parameters[name].kind
                if kind is inspect.Parameter.VAR_KEYWORD:
                    named.update(value)
                elif kind is not inspect.Parameter.VAR_POSITIONAL and name != "self":
                    named[name] = value
    fields: dict[str, object] = {}
    shapes = []
    for name, value in sorted(named.items()):
        if name == "collection_name" and isinstance(value, str):
            fields["collection"] = _ID.sub("?", value)
        elif isinstance(value, FilterExpression):
            shape = _filter_shape(value)
            shapes.append(f"{name}={shape or 'none'}")
        elif isinstance(value, bool):
            fields[f"arg_{name}"] = value
        elif isinstance(value, int):
            if name in _SIZE_ARGUMENTS:
                fields[f"arg_{name}"] = value
        elif isinstance(value, Sized) and not isinstance(value, (str, bytes)):
            fields[f"arg_{name}"] = len(value)
            # A batch of searches: the filter of each, once per distinct shape.
            inner = sorted({_filter_shape(f) for item in (value if isinstance(value, (list, tuple)) else ())
                            if isinstance(f := getattr(item, "filter", None), FilterExpression)})
            shapes.extend(f"{name}.filter={shape or 'none'}" for shape in inner)
            limits = [item.limit for item in (value if isinstance(value, (list, tuple)) else ()) if type(getattr(item, "limit", None)) is int]
            if limits:
                fields[f"arg_{name}_limit"] = max(limits)
    statement = " ".join([op, *shapes])
    fields["fingerprint"] = statement_fingerprint(statement)
    if statement_shown():  # DB_SLOW_QUERY_STATEMENT=off keeps the fingerprint alone, here as in the graph clients' records
        fields["statement"] = statement
    return fields


def log_if_slow(fn: Callable[..., Any], store_name: str, op: str, started: float, args: tuple[Any, ...], kwargs: Mapping[str, Any],
                *, outcome: str = "success", allowance: int = 1) -> None:
    """Write ``db.query.slow`` when the call that began at *started* (``time.monotonic``) took its kind's threshold, *allowance*
    times over (an upsert is allowed it once per batch of points). Never raises."""
    try:
        threshold = _threshold_ms(op) * max(1, allowance)
        took_ms = round((time.monotonic() - started) * 1000)
        level = slow_query_level(logging.INFO)  # a new record: nothing reads it at WARNING
        if not threshold or took_ms < threshold or not logger.isEnabledFor(level):
            return
        here = sys._getframe(1)
        caller = _first_outside(here, _SKIP)
        where = caller or here
        name = f"{caller.f_globals.get('__name__', '').rsplit('.', 1)[-1]}.{caller.f_code.co_qualname}" if caller else "unknown"
        record = logger.makeRecord(
            logger.name, level, where.f_code.co_filename, where.f_lineno, "db.query.slow", (), None, where.f_code.co_name,
            event_fields("db.query.slow", {
                "backend": store_name, "db_system": store_name, "op": op, **describe_call(fn, op, args, kwargs), "caller": name,
                "duration_ms": took_ms, "loop_held_ms": round(loop_held_seconds(started) * 1000), "threshold_ms": threshold,
                "outcome": outcome,
            }),
        )
        logger.handle(record)
    except Exception:  # a log record never breaks the call it describes
        pass
