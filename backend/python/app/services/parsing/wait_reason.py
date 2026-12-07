"""Tells a record that it is waiting for a parsing slot while the wait is going on.

The parsing client waits out a 429 inside one delivery. During that wait the record is IN_PROGRESS with nothing to
show for it; this module writes ``WAITING_FOR_PARSING_CAPACITY`` as its reason so people can see why, and takes the
text away once the parse has gone through.

Writes are conditional, so a reason the record already has is never overwritten, and neither is a record that has
left IN_PROGRESS. At most two writes and two clears are made per delivery.
"""
from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from typing import Any, Protocol

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import spawn_in_request
from app.utils.user_errors import WAITING_FOR_PARSING_CAPACITY

logger = logging.getLogger(__name__)


class GraphWriter(Protocol):
    async def update_node_fields_if_match(
        self, key: str, collection: str, updates: dict[str, Any], expected: dict[str, Any],
    ) -> bool: ...

MAX_WRITES_PER_DELIVERY = 2
MAX_CLEARS_PER_DELIVERY = 2
# How long a settle waits for a write that is still in flight.
PENDING_WRITE_WAIT_S = 5.0

_IN_PROGRESS = "IN_PROGRESS"


class _Sink:
    """The record one delivery writes its wait text to, and what has been written so far."""

    def __init__(self, record_id: str, graph_provider: GraphWriter) -> None:
        self.record_id = record_id
        self.graph_provider = graph_provider
        self.writes = 0
        self.clears = 0
        # A write has been scheduled since the last settle that finished with it.
        self.outstanding = False
        self.task: asyncio.Task[bool] | None = None
        # The wait text is on the record (a write of ours applied).
        self.landed = False


_sink: ContextVar[_Sink | None] = ContextVar("parsing_wait_reason_sink", default=None)


def bind_wait_reason_sink(record_id: str, graph_provider: GraphWriter) -> None:
    """Make waits in this delivery write to ``record_id``. Called once the attempt has started."""
    _sink.set(_Sink(record_id, graph_provider))


def release_wait_reason_sink() -> None:
    """Forget the record, so the next delivery on this task starts with no sink."""
    _sink.set(None)


async def _write(sink: _Sink) -> bool:
    try:
        # Only while the record is still IN_PROGRESS: a write that arrives after a terminal status was written is refused.
        sink.landed = bool(
            await sink.graph_provider.update_node_fields_if_match(
                sink.record_id,
                CollectionNames.RECORDS.value,
                {"reason": WAITING_FOR_PARSING_CAPACITY},
                {"indexingStatus": _IN_PROGRESS, "reason": None},
            )
        )
        return sink.landed
    except Exception as exc:  # a status text is never worth failing a parse
        logger.warning("Could not write the parsing-capacity wait reason: %s", type(exc).__name__)
        return False


def clearing_fields() -> dict[str, None]:
    """The reason clear that belongs in the write that ends the record's run (a terminal status).

    The wait text is taken away by the same write that settles the status, not by a later one, so a wait write that
    was slow to land cannot outlive the run. Empty when this delivery wrote none, or its write was refused.
    """
    sink = _sink.get()
    if sink is None or sink.task is None or not (sink.landed or not sink.task.done()):
        return {}
    return {"reason": None}


def note_parsing_capacity_wait() -> None:
    """A parse is waiting for capacity. Schedules the reason write unless one is already outstanding or the cap is used."""
    sink = _sink.get()
    if sink is None or sink.outstanding or sink.writes >= MAX_WRITES_PER_DELIVERY:
        return
    write = _write(sink)
    try:
        # Child work of this delivery: it keeps the delivery's context (and so its org) for the store call.
        sink.task = spawn_in_request(write, name="parsing-capacity-wait-reason")
    except RuntimeError:  # no running loop: nothing can be written
        write.close()
        return
    sink.writes += 1
    sink.outstanding = True


async def settle_wait_reason(*, clear: bool = True) -> None:
    """Wait for the pending write and, with ``clear``, take the text away if it is still ours.

    No-op when nothing was written since the last settle. A write that does not finish in time stays outstanding, so
    a later settle waits for it again. Without ``clear`` (the parse failed) only the pending write is awaited, so none
    lands after the failure path has written its own reason. Never raises (a cancellation excepted).
    """
    sink = _sink.get()
    if sink is None or not sink.outstanding or sink.task is None:
        return
    try:
        written = await asyncio.wait_for(asyncio.shield(sink.task), PENDING_WRITE_WAIT_S)
    except asyncio.TimeoutError:
        logger.warning("The parsing-capacity wait reason write is still pending")
        return
    except Exception as exc:
        logger.warning("The parsing-capacity wait reason write failed: %s", type(exc).__name__)
        written = False
    if not clear:
        return
    sink.outstanding = False
    if not written or sink.clears >= MAX_CLEARS_PER_DELIVERY:
        return
    sink.clears += 1
    try:
        await sink.graph_provider.update_node_fields_if_match(
            sink.record_id,
            CollectionNames.RECORDS.value,
            {"reason": None},
            {"reason": WAITING_FOR_PARSING_CAPACITY, "indexingStatus": _IN_PROGRESS},
        )
        sink.landed = False  # only once the clear went through: a failed one leaves the text for the run-end write
    except Exception as exc:
        logger.warning("Could not clear the parsing-capacity wait reason: %s", type(exc).__name__)
