"""An opt-in trace of how a search decided access: for debugging and for tests.

``recording()`` makes the searches run inside it note, per search call, every hit-admission check they make (the ids
asked and the ids granted) and the route they took (which path, whether the narrow-access memo was set, which
collections were read). Outside ``recording()`` every ``note_*`` function returns at once and nothing is kept, so a
search that is not being traced behaves, and costs, as it did before.

Each check is recorded faithfully, in the form it was issued (by virtual record id, or by record node as well). The
trace derives nothing from the forms; a consumer that needs a replay works that out itself.

What is noted, per call of ``search_with_filters`` and ``search_lexical``: the access check that admits each page of hits
(container attempts, the record-id search and its replacement, the delegated caller's narrowing, hits a publication
admits), and the deeper read that source diversity makes for candidates (phase ``candidates``, kept apart: a candidate
is served only if diversity picks it). What is not: checks that decide something other than a hit (the location trail
names, the selection resolution) and the shadow comparator's own work (it runs under ``isolated()``).

A check that raises is recorded as ``unavailable`` (``watch_check``), not as every id denied. ``path`` is the route of the
page; the route of source diversity's deeper read is ``candidates_path``, so a candidate read never rewrites the page's.

A ``ContextVar`` carries the recorder, like ``degraded_notice``: tasks a traced search spawns share it, a task started
with an emptied context (``asyncio.create_task(..., context=contextvars.Context())``) sees none, and ``isolated()``
hides it from the code in its block and the tasks that block starts. Each traced call gets a trace of its own
(``traced_call``), so the several searches of one request do not merge. A note made outside any traced call goes to a
call of its own: one per context that makes such notes.
"""
from __future__ import annotations

import contextlib
import functools
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, ParamSpec, TypeVar

from app.utils.request_deadline import await_bounded

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable, Iterator

_P = ParamSpec("_P")
_T = TypeVar("_T")

PAGE: Literal["page"] = "page"
CANDIDATES: Literal["candidates"] = "candidates"

Via = Literal["check", "caller", "publication"]
Phase = Literal["page", "candidates"]
Form = Literal["vrid", "node"]


@dataclass(frozen=True)
class AccessOutcome:
    """One access check: what was asked and which of it was granted (a subset of ``asked``).

    ``unavailable``: the check could not run (the graph did not answer), which is not the same as every id denied.
    ``via``: ``"check"`` (the graph's access check), ``"caller"`` (the check of the caller an agent runs for: it can
    only narrow what the first check granted) or ``"publication"`` (the hits only a publication discloses: no access
    check; with a scope on the turn, only those whose place lies inside it are granted).
    ``phase``: ``"page"`` or ``"candidates"``.
    ``form`` and ``nodes`` record the call as it was issued: ``form`` is ``"vrid"`` (asked by virtual record id alone) or
    ``"node"`` (asked by record node as well, ``nodes`` being the record node ids passed). The two forms decide by
    different keys and can answer differently for the same id, so a reader of the trace needs to know which was used.
    Nothing is derived from them here.
    ``issued``: ``False`` when the outcome was decided without a check being sent: the caller an agent runs for could not
    be resolved to a graph user (everything asked is denied), or that lookup itself failed (``unavailable``).
    """

    asked: frozenset[str]
    granted: frozenset[str]
    unavailable: bool = False
    via: Via = "check"
    phase: Phase = PAGE
    form: Form = "vrid"
    nodes: frozenset[str] = frozenset()
    issued: bool = True


@dataclass
class CallTrace:
    """What one call of a search did."""

    checks: list[AccessOutcome] = field(default_factory=list)
    path: str | None = None  # the page's route: "container", "container_record_id" (a record-id search took part) or "record_id"
    candidates_path: str | None = None  # the route of source diversity's deeper read, when it differs in kind ("record_id")
    memo: bool | None = None  # the narrow-access memo was set for the scope when the route was chosen
    collections: tuple[str, ...] | None = None

    def _ran(self, phase: str | None) -> list[AccessOutcome]:
        return [c for c in self.checks if not c.unavailable and (phase is None or c.phase == phase)]

    @staticmethod
    def _asked(rows: list[AccessOutcome]) -> frozenset[str]:
        return frozenset().union(*(c.asked for c in rows))

    @staticmethod
    def _granted(rows: list[AccessOutcome]) -> frozenset[str]:
        first = frozenset().union(*(c.granted for c in rows if c.via != "caller"))
        narrowed = frozenset().union(*(c.asked - c.granted for c in rows if c.via == "caller"))
        return first - narrowed

    @property
    def asked(self) -> frozenset[str]:
        """The ids the page's checks asked about."""
        return self._asked(self._ran(PAGE))

    def _admitted(self, phase: str) -> frozenset[str]:
        # A caller check that could not run admits none of what it was asked: the search does not serve those ids.
        rows = [c for c in self.checks if c.phase == phase and (not c.unavailable or c.via == "caller")]
        return self._granted(rows)

    @property
    def granted(self) -> frozenset[str]:
        """The ids the page's checks admitted: granted by a check or a publication and not denied to the caller (a caller
        check that could not run denies what it was asked)."""
        return self._admitted(PAGE)

    @property
    def candidates_asked(self) -> frozenset[str]:
        return self._asked(self._ran(CANDIDATES))

    @property
    def candidates_granted(self) -> frozenset[str]:
        return self._admitted(CANDIDATES)

    @property
    def unavailable(self) -> bool:
        """Some check could not run."""
        return any(c.unavailable for c in self.checks)


@dataclass
class SearchTrace:
    calls: list[CallTrace] = field(default_factory=list)
    closed: bool = False  # set when ``recording()`` ends, whatever context ends it
    # The recording and call this one was opened inside: resumed where this one was closed from another context.
    outer: SearchTrace | None = field(default=None, repr=False, compare=False)
    outer_call: CallTrace | None = field(default=None, repr=False, compare=False)

    @property
    def last(self) -> CallTrace | None:
        return self.calls[-1] if self.calls else None


_recorder: ContextVar[SearchTrace | None] = ContextVar("search_trace", default=None)
_call: ContextVar[CallTrace | None] = ContextVar("search_trace_call", default=None)
_phase: ContextVar[Phase] = ContextVar("search_trace_phase", default=PAGE)


def _live() -> SearchTrace | None:
    """The recorder of this context, unless its ``recording()`` has ended. A recording closed from another context cannot
    be reset where it was entered, so its recorder stays set there: this context then goes back to the recording (and the
    call) it was opened inside, as the reset would have done, and points its own variables at them."""
    trace = _recorder.get()
    if trace is None or not trace.closed:
        return trace
    call = None
    while trace is not None and trace.closed:
        trace, call = trace.outer, trace.outer_call
    _recorder.set(trace)
    _call.set(call if trace is not None else None)
    return trace


def _restore(var: ContextVar, token: Token) -> None:
    """Put ``var`` back as it was before ``token``. Closed from another context the token cannot be used, and nothing is set
    instead: writing the old value here would switch off whatever this context is recording. A recorder closed that way is
    inert through its ``closed`` flag; the call and phase variables are scoped to one function call and end where they began."""
    with contextlib.suppress(ValueError):
        var.reset(token)


def active() -> bool:
    """Whether a search made now is being traced."""
    return _live() is not None


@contextlib.contextmanager
def recording() -> Iterator[SearchTrace]:
    """Trace the searches made in this block (and in the tasks they spawn); the context is as it was after it."""
    trace = SearchTrace(outer=_live(), outer_call=_call.get())
    rec_token, call_token = _recorder.set(trace), _call.set(None)
    try:
        yield trace
    finally:
        trace.closed = True
        _restore(_call, call_token)
        _restore(_recorder, rec_token)


@contextlib.contextmanager
def isolated() -> Iterator[None]:
    """Hide the recorder from the code in this block, and from the tasks it starts (they copy the context)."""
    rec_token, call_token = _recorder.set(None), _call.set(None)
    try:
        yield
    finally:
        _restore(_call, call_token)
        _restore(_recorder, rec_token)


@contextlib.contextmanager
def phase(name: Phase) -> Iterator[None]:
    """Mark the checks noted in this block (and in the tasks it starts) as belonging to ``name``."""
    token = _phase.set(name)
    try:
        yield
    finally:
        _restore(_phase, token)


@contextlib.contextmanager
def _call_scope() -> Iterator[CallTrace | None]:
    trace = _live()
    if trace is None:
        yield None
        return
    mine = CallTrace()
    trace.calls.append(mine)
    token = _call.set(mine)
    try:
        yield mine
    finally:
        _restore(_call, token)


def in_phase(name: Phase) -> Callable[[Callable[_P, Awaitable[_T]]], Callable[_P, Awaitable[_T]]]:
    """Run an async function with its checks noted as phase ``name``."""

    def wrap(fn: Callable[_P, Awaitable[_T]]) -> Callable[_P, Awaitable[_T]]:
        @functools.wraps(fn)
        async def run(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            if _live() is None:
                return await fn(*args, **kwargs)
            with phase(name):
                return await fn(*args, **kwargs)

        return run

    return wrap


def isolated_call(fn: Callable[_P, Awaitable[_T]]) -> Callable[_P, Awaitable[_T]]:
    """Run an async function under ``isolated()``: wherever and however it is started, it records nothing."""

    @functools.wraps(fn)
    async def run(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        with isolated():
            return await fn(*args, **kwargs)

    return run


def traced_call(search: Callable[_P, Awaitable[_T]]) -> Callable[_P, Awaitable[_T]]:
    """Give each call of a search coroutine its own trace. Not recording: one context-variable read, then the call."""

    @functools.wraps(search)
    async def run(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        if _live() is None:
            return await search(*args, **kwargs)
        with _call_scope():
            return await search(*args, **kwargs)

    return run


def _current() -> CallTrace | None:
    trace = _live()
    if trace is None:
        return None
    mine = _call.get()
    if mine is None:  # a note from outside a traced call: it keeps a call of its own
        mine = CallTrace()
        trace.calls.append(mine)
        _call.set(mine)
    return mine


async def watch_check(
    check: Awaitable[_T], asked: Iterable[str], *, via: Via = "check", form: Form = "vrid", nodes: Iterable[str] = (),
    issued: bool = True, timeout: float | None = None,
) -> _T:
    """Await an access check (bounded by ``timeout`` when set); one that raises is noted as ``unavailable`` (it could
    not run) and the error goes on. The caller notes the answer. Nothing is noted when nothing was asked."""
    if _live() is None:
        return await await_bounded(check, timeout, timeout_message="Permission verification timed out")
    try:
        return await await_bounded(check, timeout, timeout_message="Permission verification timed out")
    except Exception:
        ids = frozenset(asked)
        if ids:
            note_access_check(ids, (), unavailable=True, via=via, form=form, nodes=nodes, issued=issued)
        raise


def note_access_check(
    asked: Iterable[str], granted: Iterable[str], *, unavailable: bool = False, via: Via = "check",
    form: Form = "vrid", nodes: Iterable[str] = (), issued: bool = True,
) -> None:
    """One access check, as issued: the ids asked and granted, and its ``form``, ``nodes`` and ``issued`` (see
    ``AccessOutcome``). ``unavailable``: it could not run (``granted`` is then empty)."""
    if _live() is None:
        return
    mine = _current()
    if mine is not None:
        ids = frozenset(asked)
        mine.checks.append(AccessOutcome(
            asked=ids, granted=frozenset(granted) & ids, unavailable=unavailable, via=via, phase=_phase.get(),
            form=form, nodes=frozenset(nodes), issued=issued,
        ))


def note_path(kind: str | None = None, *, memo: bool | None = None, collections: Iterable[str] | None = None) -> None:
    """The route of the search; each part is set when given and the last value wins."""
    if _live() is None:
        return
    mine = _current()
    if mine is None:
        return
    if kind is not None:
        if _phase.get() == CANDIDATES:  # the deeper read's route is not the page's
            mine.candidates_path = kind
        else:
            mine.path = kind
    if memo is not None:
        mine.memo = bool(memo)
    if collections is not None:
        mine.collections = tuple(collections)


__all__ = [
    "CANDIDATES", "PAGE", "AccessOutcome", "CallTrace", "SearchTrace", "active", "isolated", "note_access_check",
    "in_phase", "isolated_call", "note_path", "phase", "recording", "traced_call", "watch_check",
]
