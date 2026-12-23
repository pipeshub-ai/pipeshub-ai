"""The capture runtime of one process, and the wrapper every graph provider method runs through.

The wrapper is installed on every public coroutine method of a provider that captures (``IGraphDBProvider.__init_subclass__``), whatever the
switch says, so a process never has to be restarted to start capturing. While capture is off a call costs one attribute read. The first
call of the process reads the switch (``ControlSource``) before it goes on; with no source configured capture is off and nothing is read.
A switch that cannot be read refuses the call, and the next call reads it again: silence is never taken for "off".

Nothing arms in this build: a switch that says ``armed`` while ``REGISTRY_COMPLETE`` is false refuses every call instead, because this
build cannot tell which calls write. ``REGISTRY_COMPLETE`` may be set only once every precondition listed under "Arming" in
``graph_db/AGENTS.md`` holds.

A marker for a write that already landed is never an error for that write: one that cannot be recorded is kept in memory and written
again before the next captured write, and until it is written every captured write is refused.
"""
from __future__ import annotations

import contextvars
import functools
import inspect
import threading
from collections.abc import Callable, Sequence
from enum import Enum
from typing import Any

from app.core.org_context import bound_org_id
from app.services.graph_db.capture.ledger import Ledger, Ticket
from app.services.graph_db.capture.ports import (
    CaptureSink,
    Control,
    ControlSource,
    GraphCaptureUnavailable,
    Intent,
    Outcome,
    UncapturedGraphWrite,
)
from app.utils.wrap_coroutines import wrap_coroutines

# Set only by the change that gives every write method of the providers a capture spec, with the checks that prove it.
REGISTRY_COMPLETE = False

T_WRITE_SECONDS = 300.0
_TRANSACTION_ENDS = frozenset({"commit_transaction", "rollback_transaction"})


class _Call:
    """The captured provider call this context runs in. A task spawned in it inherits it, so it counts only while the call is open."""

    __slots__ = ("open", "unsure")

    def __init__(self) -> None:
        self.open, self.unsure = True, False


_current_call: contextvars.ContextVar[_Call | None] = contextvars.ContextVar("graph_capture_call", default=None)

Spec = Callable[[dict[str, Any]], Sequence[Intent]]


class State(Enum):
    UNKNOWN = "unknown"
    OFF = "off"
    PLANNED = "planned"
    ARMED = "armed"
    RETIRED = "retired"
    REFUSED = "refused"


_SWITCH = {s.value: s for s in (State.OFF, State.PLANNED, State.ARMED, State.RETIRED)}


class CaptureRuntime:
    def __init__(self) -> None:
        self._observing = False
        self._pending_lock = threading.Lock()
        self.reset()

    def reset(
        self, source: ControlSource | None = None, sink: CaptureSink | None = None, *, strict: bool = False, t_write: float = T_WRITE_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.source, self.sink, self.strict = source, sink, strict
        self.ledger = Ledger(t_write, clock) if clock else Ledger(t_write)
        self.epoch = 0
        self._pending: list[tuple[list[str], str]] = []  # markers of writes that landed, not recorded yet
        self.state = State.OFF if source is None else State.UNKNOWN
        self._observe(on=False)

    async def start(self) -> None:
        """Read the switch before this process writes (and again after every failed read)."""
        try:
            self.apply(await self.source.read())  # type: ignore[union-attr]
        except Exception as e:
            raise GraphCaptureUnavailable("the graph capture switch could not be read") from e

    def apply(self, control: Control) -> None:
        state = _SWITCH[control.state]  # any other value is a switch this build cannot read
        if state is State.ARMED and not REGISTRY_COMPLETE:
            state = State.REFUSED
        self.epoch, self.state = control.epoch, state
        self._observe(on=state is State.ARMED)

    def _observe(self, *, on: bool) -> None:
        if on or self._observing:  # the clients are imported only once capture is armed
            _install_observer(self.observe if on else None)
            self._observing = on

    async def call(self, fn: Callable, name: str, args: tuple, kwargs: dict) -> Any:  # noqa: ANN401
        if self.state is State.UNKNOWN:
            await self.start()
        if self.state is State.REFUSED:
            raise GraphCaptureUnavailable("graph capture is armed but this build cannot capture its writes")
        if name in _TRANSACTION_ENDS:
            return await self._end_transaction(fn, args, kwargs)
        spec = _spec(type(args[0]), name) if self.state is State.ARMED and args else None
        if spec is None:
            return await fn(*args, **kwargs)
        arguments = _arguments(fn, args, kwargs)
        intents = list(spec(arguments))
        if not intents:
            return await fn(*args, **kwargs)
        if not await self._flush():
            raise GraphCaptureUnavailable("graph writes are refused: the capture marker of an earlier write is not recorded yet")
        ticket = await self.record(arguments.get("org_id") or bound_org_id(), intents, arguments.get("transaction"))
        call = _Call()
        token = _current_call.set(call)
        try:
            result = await fn(*args, **kwargs)
        except BaseException:
            self.settle(ticket, "unknown")
            raise
        finally:
            call.open = False
            _current_call.reset(token)
        self.settle(ticket, "unknown" if call.unsure else "done")  # a statement whose outcome the store could not tell
        return result

    async def record(self, org_id: str | None, intents: Sequence[Intent], txn: str | None) -> Ticket:
        if not org_id and self.strict:
            raise UncapturedGraphWrite("a graph write with no org to record it under")
        ticket = self.ledger.begin(txn)
        try:
            if org_id:
                seqs = await self.sink.intents(org_id, intents)  # type: ignore[union-attr]
            else:
                seqs = await self.sink.markers(sorted({i.coll for i in intents}), "org_unresolved")  # type: ignore[union-attr]
        except BaseException as e:
            self.ledger.settle(ticket, "unknown")  # the insert may have landed: hold the floor for as long as a write could run
            if isinstance(e, Exception):
                raise GraphCaptureUnavailable("the graph write was refused: its keys could not be recorded") from e
            raise
        self.ledger.recorded(ticket, seqs)
        return ticket

    def settle(self, ticket: Ticket, outcome: Outcome) -> None:
        self.ledger.settle(ticket, outcome)

    async def _end_transaction(self, fn: Callable, args: tuple, kwargs: dict) -> Any:  # noqa: ANN401
        txn = _arguments(fn, args, kwargs).get("transaction")
        try:
            result = await fn(*args, **kwargs)
        except BaseException:
            if txn:
                self.ledger.end_transaction(txn, "unknown")
            raise
        if txn:
            self.ledger.end_transaction(txn, "done")
        return result

    async def observe(self, store: str, collections: Sequence[str], ddl: bool, *, unsure: bool = False) -> None:  # noqa: FBT001
        """Called by a store client after a statement that wrote, or that failed and may have written (``unsure``); registered only while
        armed. Never raises for the write: a marker that cannot be recorded is kept and refuses later writes until it is."""
        if self.state is not State.ARMED:
            return
        call = _current_call.get()
        inside = call is not None and call.open
        if inside and unsure:
            call.unsure = True  # its ticket is held for the write timeout
        if ddl:
            await self._mark(collections, "ddl")
        elif not inside:
            if self.strict:
                raise UncapturedGraphWrite(f"a {store} write outside a captured provider call")
            await self._mark(list(collections) or ["*"], "bypass")

    async def _mark(self, collections: Sequence[str], reason: str) -> None:
        with self._pending_lock:
            self._pending.append((list(collections), reason))
        if not await self._flush() and self.strict:
            raise GraphCaptureUnavailable("a capture marker could not be recorded")

    async def _flush(self) -> bool:
        """Record the markers kept from earlier writes; True only once none is left. A marker stays kept until it is recorded, so a
        flush running beside another never sees an empty list early; two may record the same marker, which only re-copies it twice."""
        while True:
            with self._pending_lock:
                if not self._pending:
                    return True
                marker = self._pending[0]
            try:
                await self.sink.markers(*marker)  # type: ignore[union-attr]
            except Exception:
                return False
            with self._pending_lock:
                if self._pending and self._pending[0] is marker:
                    del self._pending[0]

RUNTIME = CaptureRuntime()


def _spec(cls: type, name: str) -> Spec | None:
    for klass in cls.__mro__:
        spec = vars(klass).get("__capture_specs__", {}).get(name)
        if spec is not None:
            return spec
    return None


@functools.cache
def _signature(fn: Callable) -> inspect.Signature:
    return inspect.signature(fn)


def _arguments(fn: Callable, args: tuple, kwargs: dict) -> dict[str, Any]:
    bound = _signature(fn).bind(*args, **kwargs)
    bound.apply_defaults()
    return dict(bound.arguments)


def _install_observer(observer: Callable | None) -> None:
    from app.services.graph_db.arango.arango_http_client import ArangoHTTPClient
    from app.services.graph_db.neo4j.neo4j_client import Neo4jClient

    Neo4jClient.write_observer = observer
    ArangoHTTPClient.write_observer = observer


def install_capture(cls: type) -> None:
    """Route every public coroutine method of ``cls``, inherited ones included, through the capture runtime.

    An inherited method is wrapped on the class that defines it (a mixin, the interface), so ``vars(cls)`` still tells which methods ``cls``
    overrides; a class that never captures shares those wrappers, which stay off unless its process configures a switch.
    """
    runtime, off = RUNTIME, State.OFF

    def make(fn: Callable, name: str) -> Callable:
        @functools.wraps(fn)
        async def captured(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            # a class that never captures (the copy's PostgreSQL target) shares mixin wrappers: never refused by a source's switch
            if runtime.state is off or (args and not getattr(args[0], "captures_writes", True)):
                return await fn(*args, **kwargs)
            return await runtime.call(fn, name, args, kwargs)
        return captured

    for klass in cls.__mro__:
        if klass is not object:
            wrap_coroutines(klass, make, mark="_graph_captured")
