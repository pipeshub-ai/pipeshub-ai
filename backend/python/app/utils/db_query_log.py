"""One record per database client call that failed or was slow (contract: docs/logging.md, "Database queries (Python)").

The ArangoDB and Neo4j clients decorate their query methods with :func:`query_logged`; the Postgres runtime calls
:func:`query_ended` per statement. The record is an operation record: it does not mark the exception as logged, so the layer
that handles the failure still writes its own line, with the one stack. It never carries the driver's text or a bound value: a
statement is written as its template (:func:`statement_template`), with its fingerprint.
"""

import functools
import hashlib
import inspect
import json
import logging
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from types import FrameType
from typing import Any, TypeVar

from app.utils.error_class import is_stamped, level_for, mark_error
from app.utils.logging_fields import event_fields
from app.utils.store_timing import note_store_failure, note_store_success

DEFAULT_SLOW_QUERY_MS = 500
Describe = Callable[[Exception], tuple[str | int | None, str, Mapping[str, object], bool]]
"""(code, error_class, extra fields, hide_text) of a driver error."""

_T = TypeVar("_T")


def _threshold(environ: Mapping[str, str]) -> int:
    """``DB_SLOW_QUERY_MS``: milliseconds, ``0`` turns slow records off; anything unusable means the default."""
    try:
        value = int(environ.get("DB_SLOW_QUERY_MS", ""))
    except ValueError:
        return DEFAULT_SLOW_QUERY_MS
    return value if value >= 0 else DEFAULT_SLOW_QUERY_MS


def slow_query_ms() -> int:
    """The current ``DB_SLOW_QUERY_MS``, read per call: some services import this module before they load ``.env``."""
    return _threshold(os.environ)


def slow_query_level(default: int = logging.WARNING) -> int:
    """``DB_SLOW_QUERY_LEVEL``: ``INFO`` or ``WARNING`` for every ``db.query.slow`` record; unset or anything else means
    *default* (WARNING for the graph and Postgres clients, as before the setting existed)."""
    return {"INFO": logging.INFO, "WARNING": logging.WARNING, "WARN": logging.WARNING}.get(
        os.environ.get("DB_SLOW_QUERY_LEVEL", "").strip().upper(), default
    )


DB_SYSTEMS = {"arango": "arangodb", "postgres": "postgresql"}
"""``db_system`` of a ``backend`` whose name differs from it: the store's name as every slow-query record spells it."""

STATEMENT_CHARS = 2000
PARAMETER_CHARS = 200
SCAN_CHARS = 20_000
# One pass from the left, each alternative read whole: a backtick-quoted name (kept as written, numbers and quotes in it
# included), a quoted string and a number (each "?"), a comment (dropped, so an apostrophe in one is not a quote). A
# string, name or comment that never closes runs to the end in one match, so no alternative can fail after it has started:
# nothing is scanned twice, and what follows an open quote is taken for the string it may be.
_TOKEN = re.compile(
    r"""(?P<name>`(?:[^`]|``)*(?:`|\Z))"""
    r"""|(?P<text>'(?:[^'\\]|\\.)*(?:'|\\?\Z)|"(?:[^"\\]|\\.)*(?:["]|\\?\Z))"""
    r"""|(?P<comment>//[^\n]*|/\*(?:[^*]|\*(?!/))*(?:\*/|\Z))"""
    r"""|(?P<number>(?<![\w$])-?(?:0[xX][0-9a-fA-F_]+|0[oO][0-7_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d[\d_]*)?)(?!\w))""",
    re.DOTALL,
)
_LIST = re.compile(r"\[\s*\?(?:\s*,\s*\?)*\s*\]")


_KEPT = re.compile("\x00(\\d+)\x00")


def statement_template(text: str) -> str:
    """A statement without its literals: every quoted string and number is ``?`` (a list of them ``[?..]``, whatever its
    length) and white space is single, so one statement built with different values has one template. ``$name`` parameters
    and backtick-quoted names stay as written. Comments are left out. Only the first :data:`SCAN_CHARS` characters are read.

    A quote that never closes, or closes beyond what is read, takes the rest of the text with it. It is a text rule, not a
    parser: a value written into a name (a label or property built from data) is not recognised as a literal and stays."""
    names: list[str] = []

    def without_value(token: re.Match[str]) -> str:
        kind = token.lastgroup
        if kind == "name":  # set aside whole: the white space and brackets in a name are not the statement's
            names.append(token.group())
            return f"\x00{len(names) - 1}\x00"
        return " " if kind == "comment" else "?"

    template = _LIST.sub("[?..]", " ".join(_TOKEN.sub(without_value, text[:SCAN_CHARS].replace("\x00", "")).split()))
    return _KEPT.sub(lambda kept: names[int(kept.group(1))], template) if names else template


def statement_fingerprint(template: str) -> str:
    """Sixteen hex characters that name a statement template: the same for every run of one statement, in every process."""
    return hashlib.sha256(template.encode("utf-8", "replace")).hexdigest()[:16]


def statement_shown() -> bool:
    """``DB_SLOW_QUERY_STATEMENT``: ``off`` leaves the template out and keeps the fingerprint."""
    return os.environ.get("DB_SLOW_QUERY_STATEMENT", "").strip().lower() not in ("off", "false", "0", "fingerprint")


def _parameters_shown() -> bool:
    """``DB_SLOW_QUERY_PARAMETERS``: ``true`` adds the bound values. Off unless asked for: they are the deployment's data."""
    return os.environ.get("DB_SLOW_QUERY_PARAMETERS", "").strip().lower() in ("true", "1", "on", "yes")


def _statement_fields(text: object, parameters: object, facts: Mapping[str, object] | None) -> dict[str, object]:
    """The fields that name the statement of a call: its fingerprint, its template, and what the server said of it."""
    if not isinstance(text, str) or not text:
        return {}
    template = statement_template(text)
    fields: dict[str, object] = {"fingerprint": statement_fingerprint(template)}
    if statement_shown():
        fields["statement"] = template if len(template) <= STATEMENT_CHARS else template[:STATEMENT_CHARS] + "..."
    if facts:
        fields.update(facts)
    if isinstance(parameters, Mapping) and parameters and _parameters_shown():
        shown = {str(k): (v if isinstance(v, (bool, int, float)) or v is None else str(v)[:PARAMETER_CHARS]) for k, v in parameters.items()}
        fields["parameters"] = json.dumps(shown, default=str, sort_keys=True)[:STATEMENT_CHARS]
    return fields


CALLER_FRAME: ContextVar[FrameType | None] = ContextVar("db_query_caller_frame", default=None)
"""The caller of a call that runs in another task (a Postgres provider transaction, the first run of a Knowledge Hub listing
statement on Neo4j): found while that caller's stack was live."""

EXPECTED_CODES: ContextVar[frozenset[str | int]] = ContextVar("db_query_expected_codes", default=frozenset())
"""Driver codes the caller expects as an ordinary answer (an insert that finds the row already there)."""


@contextmanager
def expecting(*codes: str | int) -> Iterator[None]:
    """Within the block, a call that fails with one of ``codes`` is logged at DEBUG, not at its class's level: the caller treats
    that failure as an answer. Any other failure keeps its level."""
    token = EXPECTED_CODES.set(EXPECTED_CODES.get() | frozenset(codes))
    try:
        yield
    finally:
        EXPECTED_CODES.reset(token)


_SLOW_UNTOLD: ContextVar[bool] = ContextVar("db_query_slow_untold", default=False)


@contextmanager
def slow_queries_untold() -> Iterator[None]:
    """Within the block, and in the tasks begun in it, no ``db.query.slow`` is written: for an answer whose rule is that nothing
    tells how long the work behind it took. A failed call is recorded, without its ``duration_ms``. A task with a context of its
    own (``spawn_detached``) is outside, unless its work goes through :func:`untold_as_here`."""
    token = _SLOW_UNTOLD.set(True)
    try:
        yield
    finally:
        _SLOW_UNTOLD.reset(token)


def untold_as_here(work: Coroutine[Any, Any, None]) -> Coroutine[Any, Any, None]:
    """``work`` for a task that keeps nothing of its caller's context: within :func:`slow_queries_untold` when the caller is."""
    if not _SLOW_UNTOLD.get():
        return work

    async def untold() -> None:
        with slow_queries_untold():
            await work

    return untold()


# Between a caller and the client, walked through: `async with` around a unit of work, asyncio.wait_for / timeouts.
# Wrappers around a client call, not its caller. The write capture wraps every graph provider method.
_PLUMBING = (
    "contextlib", "asyncio.", "app.utils.graph_call_metrics", "app.utils.loop_bridge", "app.services.graph_db.capture.",
)
_LOOP = ("asyncio.events", "asyncio.base_events")  # the event loop running a task: nothing past it called this task
_GRAPH_PROVIDERS = "app.services.graph_db."
# Graph-provider methods that only pass a statement on (the app-lock head, retry loops, generic query entry points, the knowledge
# hub's plan, time and deadline wrappers): a call is named after whoever called them. Matched on module and name, so a same-named
# method elsewhere (a connector's execute_query) is a caller.
FORWARDERS = frozenset({
    "execute_query", "_execute_hinted", "_run_one_of_hinted", "execute_aql", "_run_under_app_lock",
    "_kh_query", "_kh_run", "_kh_timed", "_kh_until_deadline",
    "_retry_write_conflicts", "_retry_clashes", "_run_idempotent_write", "_retry_idempotent_write",
})


def _first_outside(frame: FrameType | None, skip: tuple[str, ...]) -> FrameType | None:
    """The first live frame outside ``skip``, this module and graph-provider :data:`FORWARDERS` (one with no caller of its own
    still counts), or None when the walk reaches the task's root (the loop) first."""
    passed = skip + _PLUMBING  # built once per walk, not once per frame: this runs on every graph call
    while frame is not None:
        name = frame.f_globals.get("__name__", "")
        if name in _LOOP:
            return None
        if name != __name__ and not name.startswith(passed) and not (
            frame.f_code.co_name in FORWARDERS and name.startswith(_GRAPH_PROVIDERS) and frame.f_back is not None
        ):
            return frame
        frame = frame.f_back
    return None


def caller_origin(skip: tuple[str, ...]) -> FrameType | None:
    """The caller of the function that calls this, for work that will run in another task (a Postgres provider transaction).
    Found now, while the caller's stack is live: once it awaits the other task its frame is suspended (``f_back`` is None) and
    cannot be walked to. Else the origin this context inherited. Set it in :data:`CALLER_FRAME` around the work."""
    return _first_outside(sys._getframe(2), skip) or CALLER_FRAME.get()


def _described(describe: Describe, exc: Exception) -> tuple[str | int | None, str, Mapping[str, object], bool]:
    try:
        return describe(exc)
    except Exception:
        return None, "internal", {}, True


def _named(describe_statement: Callable[[], Mapping[str, object]]) -> Mapping[str, object]:
    try:
        return describe_statement()
    except Exception:
        return {}  # a statement that cannot be described costs its fields, not the record


def query_ended(
    logger: logging.Logger, backend: str, op: str, started: float, exc: Exception | None = None, /, *,
    describe: Describe, skip: tuple[str, ...], describe_statement: Callable[[], Mapping[str, object]] | None = None, **fields: object,
) -> None:
    """``db.query.failed`` when ``exc`` is set, ``db.query.slow`` when the call took at least :func:`slow_query_ms`.

    ``[file:line]`` and ``caller`` are the first frame outside ``skip`` past :data:`FORWARDERS` (the provider method that made the
    call), else
    :data:`CALLER_FRAME`. A failure is stamped on ``exc`` (class, hidden text) for the handler's ``log_failure``; an exception an
    inner call already recorded writes nothing. ``describe_statement`` gives the fields that name the statement, and is called only when
    the record is written. Never raises.
    """
    try:
        if exc is not None and is_stamped(exc):
            return
        duration_ms = int((time.perf_counter() - started) * 1000)
        if exc is None:
            note_store_success()
            threshold = slow_query_ms()
            if not threshold or duration_ms < threshold or _SLOW_UNTOLD.get():
                return
            event, level = "db.query.slow", slow_query_level()
            fields["threshold_ms"] = threshold
        else:
            code, cls, extra, hide_text = _described(describe, exc)
            mark_error(exc, cls, hide_text=hide_text)
            event = "db.query.failed"
            expected = code is not None and code in EXPECTED_CODES.get()
            if not expected:
                note_store_failure(cls)
            level = logging.DEBUG if expected else level_for(cls)
            fields.update(extra)
            fields.update(code=code, error_class=cls, error_type=type(exc).__name__, outcome="failure")
        if not logger.isEnabledFor(level):
            return
        if describe_statement is not None:
            fields.update(_named(describe_statement))
        here = sys._getframe(1)
        caller = _first_outside(here, skip) or CALLER_FRAME.get()
        where = caller or _first_outside(here, ()) or here  # no caller: the client's own line, not this module's
        name = f"{caller.f_globals.get('__name__', '').rsplit('.', 1)[-1]}.{caller.f_code.co_qualname}" if caller else "unknown"
        record = logger.makeRecord(
            logger.name, level, where.f_code.co_filename, where.f_lineno, event, (), None, where.f_code.co_name,
            event_fields(event, {
                "backend": backend, "db_system": DB_SYSTEMS.get(backend, backend), "op": op, **fields, "caller": name,
                **({} if _SLOW_UNTOLD.get() else {"duration_ms": duration_ms}),
            }),
        )
        logger.handle(record)
    except Exception:
        pass  # a log record never breaks the query


# The milliseconds the server itself spent on the statements of the call being timed (``db.query.slow`` says it as
# ``server_ms``): a call that took 900 ms of which the server spent 1 was waiting for a pooled connection or for the
# event loop, not running a query. A holder, not a value: the client may run the statement in another task, whose
# context is a copy.
_server_ms: ContextVar[list[int] | None] = ContextVar("db_query_server_ms", default=None)


# What the server's summary said of the statement the server spent longest on, for the same call: a holder for the same reason.
_facts: ContextVar[dict[str, object] | None] = ContextVar("db_query_facts", default=None)


def note_server_ms(ms: int) -> None:
    """Called by a client with the server-side time of one statement it ran for the call being timed."""
    holder = _server_ms.get()
    if holder is not None:
        holder.append(max(0, int(ms)))


def note_statement_facts(ms: int, /, **facts: object) -> None:
    """Called by a client, before :func:`note_server_ms`, with what else the server's summary says of the statement it ran
    (``rows``, ``database``, ``query_type``, ...; ``None`` values are left out). The facts of the run the server spent longest
    on are the ones the record carries."""
    holder, kept = _server_ms.get(), _facts.get()
    if holder is not None and kept is not None and max(0, int(ms)) >= max(holder, default=0):
        kept.clear()
        kept.update({k: v for k, v in facts.items() if v is not None})


def _argument(method: Callable[..., object], names: tuple[str, ...]) -> tuple[str, int] | None:
    """(name, position after ``self``) of the first parameter of *method* called one of *names*."""
    try:
        parameters = list(inspect.signature(method).parameters)[1:]
    except (TypeError, ValueError):
        return None
    return next(((name, parameters.index(name)) for name in names if name in parameters), None)


def _passed(where: tuple[str, int] | None, args: tuple[object, ...], kwargs: Mapping[str, object]) -> object:
    if where is None:
        return None
    return kwargs[where[0]] if where[0] in kwargs else args[where[1]] if where[1] < len(args) else None


def query_logged(
    backend: str, op: str, *, describe: Describe, skip: tuple[str, ...],
) -> Callable[[Callable[..., Awaitable[_T]]], Callable[..., Awaitable[_T]]]:
    """Decorate an async client method (``self.logger``): one :func:`query_ended` when it raises or is slow.

    Placed outside the client's own retries, so a retry it wins writes nothing. A cancellation is not a query failure.
    """
    def wrap(method: Callable[..., Awaitable[_T]]) -> Callable[..., Awaitable[_T]]:
        # A method that takes its statement as ``query`` has the record name it (``fingerprint``, ``statement``).
        query_at, parameters_at = _argument(method, ("query",)), _argument(method, ("parameters", "bind_vars"))

        def statement_of(args: tuple[object, ...], kwargs: Mapping[str, object], facts: Mapping[str, object]) -> Callable[[], dict[str, object]]:
            # Read only once the record is known to be written: a record its level suppresses costs no template.
            return lambda: _statement_fields(_passed(query_at, args, kwargs), _passed(parameters_at, args, kwargs), facts)

        @functools.wraps(method)
        async def run(self: Any, *args: object, **kwargs: object) -> _T:  # noqa: ANN401
            started = time.perf_counter()
            holder: list[int] = []
            facts: dict[str, object] = {}
            token = _server_ms.set(holder)
            noted = _facts.set(facts)
            try:
                result = await method(self, *args, **kwargs)
            except Exception as e:
                query_ended(self.logger, backend, op, started, e, describe=describe, skip=skip, describe_statement=statement_of(args, kwargs, {}))
                raise
            finally:
                _server_ms.reset(token)
                _facts.reset(noted)
            note_store_success()
            threshold = slow_query_ms()
            if threshold and (time.perf_counter() - started) * 1000 >= threshold:
                extra: dict[str, object] = {"server_ms": sum(holder)} if holder else {}
                query_ended(self.logger, backend, op, started, describe=describe, skip=skip, describe_statement=statement_of(args, kwargs, facts), **extra)
            return result
        return run
    return wrap
