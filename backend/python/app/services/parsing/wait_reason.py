"""Tells a record that it is waiting for a parsing slot while the wait is going on.

The parsing client waits out a 429 inside one delivery. During that wait the record is IN_PROGRESS with nothing to
show for it; this module writes ``WAITING_FOR_PARSING_CAPACITY`` as its reason so people can see why, and takes the
text away once the parse has gone through.

Writes are conditional, so a reason the record already has is never overwritten, and neither is a record that has
left IN_PROGRESS or is in another attempt (``processingStartedAt``, stamped by each attempt's start write). At most two
writes and two clears are made per delivery.
"""
from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from typing import Any, Protocol

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import spawn_in_request
from app.utils.error_class import log_failure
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

    def __init__(self, record_id: str, graph_provider: GraphWriter, attempt_started_at: int) -> None:
        self.record_id = record_id
        self.graph_provider = graph_provider
        # Writes and clears hold only in this attempt. ``inherited`` covers a late write in this process; a delivery
        # whose next one runs on another worker never hears of its late write, so the store has to refuse it.
        self.attempt = {"processingStartedAt": attempt_started_at}
        self.writes = 0
        self.clears = 0
        # A write has been scheduled since the last settle that finished with it.
        self.outstanding = False
        self.task: asyncio.Task[bool] | None = None
        # The wait text is on the record (a write of ours applied).
        self.landed = False
        # A write of ours may have applied without our knowing it (the store failed or the write was cancelled after it
        # was sent, or an earlier delivery's write for this record is still in flight). Kept apart from a refusal.
        self.uncertain = False
        # An earlier delivery's write for this record was still in flight when this delivery began. It can apply at any point
        # until this delivery's run-end write, so unlike ``uncertain`` no settle of this delivery's own write ends it.
        self.inherited = False


_sink: ContextVar[_Sink | None] = ContextVar("parsing_wait_reason_sink", default=None)


# Writes whose delivery ended before they finished, by record. They are left to finish (a cancelled request may still be
# applied by the store, so cancelling would only hide the outcome); the next delivery of the record is told about them.
_late_writes: dict[str, set[asyncio.Task[bool]]] = {}


def bind_wait_reason_sink(record_id: str, graph_provider: GraphWriter, *, attempt_started_at: int | None) -> None:
    """Make waits in this delivery write to ``record_id``. Called once the attempt's start write has stamped the record
    with ``attempt_started_at`` (its ``processingStartedAt``). Without a stamp no sink is bound: nothing would tell
    this attempt's record from the next one's."""
    if attempt_started_at is None:
        _sink.set(None)
        return
    sink = _Sink(record_id, graph_provider, attempt_started_at)
    # An earlier delivery's write that is still in flight can land after this delivery set the record IN_PROGRESS.
    sink.inherited = bool(_late_writes.get(record_id))
    _sink.set(sink)


def release_wait_reason_sink() -> None:
    """Forget the record, so the next delivery on this task starts with no sink.

    A write still in flight is not cancelled: it is remembered until it finishes, so a later delivery of the record takes
    the text away in its own run-end write if that write lands after the delivery that made it ended.
    """
    sink = _sink.get()
    if sink is not None and sink.task is not None and not sink.task.done():
        task, record_id = sink.task, sink.record_id
        _late_writes.setdefault(record_id, set()).add(task)

        def _finished(done: asyncio.Task[bool]) -> None:
            pending = _late_writes.get(record_id)
            if pending is not None:
                pending.discard(done)
                if not pending:
                    del _late_writes[record_id]

        task.add_done_callback(_finished)
    _sink.set(None)


async def _write(sink: _Sink) -> bool:
    try:
        # Only in this attempt and while IN_PROGRESS: a write that arrives after a terminal status, or in a later
        # attempt, is refused.
        sink.landed = bool(
            await sink.graph_provider.update_node_fields_if_match(
                sink.record_id,
                CollectionNames.RECORDS.value,
                {"reason": WAITING_FOR_PARSING_CAPACITY},
                {"indexingStatus": _IN_PROGRESS, **sink.attempt, "reason": None},
            )
        )
        return sink.landed
    except asyncio.CancelledError:
        sink.uncertain = True  # the request may have been sent before the cancel
        raise
    except Exception as exc:  # a status text is never worth failing a parse
        sink.uncertain = True  # a lost commit acknowledgement says nothing about whether the write applied
        log_failure(logger, "wait_reason.write_failed", exc, include_error_text=False)
        return False


def clearing_fields() -> dict[str, None]:
    """The reason clear that belongs in the write that ends the record's run (a terminal status).

    The wait text is taken away by the same write that settles the status, not by a later one, so a wait write that
    was slow to land cannot outlive the run. Empty when this delivery wrote none, or its write was refused.
    """
    sink = _sink.get()
    if sink is None:
        return {}
    in_flight = sink.task is not None and not sink.task.done()
    return {"reason": None} if sink.landed or sink.uncertain or sink.inherited or in_flight else {}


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
        sink.uncertain = True
        log_failure(logger, "wait_reason.write_failed", exc, include_error_text=False)
        written = False
    if not clear:
        return
    sink.outstanding = False
    # A refused write (False, and nothing uncertain) left nothing to clear; an uncertain one may have applied, and the clear
    # only takes the text away while it is still the wait text, so it is safe to try.
    if not (written or sink.uncertain) or sink.clears >= MAX_CLEARS_PER_DELIVERY:
        return
    sink.clears += 1
    try:
        await sink.graph_provider.update_node_fields_if_match(
            sink.record_id,
            CollectionNames.RECORDS.value,
            {"reason": None},
            {"indexingStatus": _IN_PROGRESS, **sink.attempt, "reason": WAITING_FOR_PARSING_CAPACITY},
        )
        sink.landed = False  # only once the clear went through: a failed one leaves the text for the run-end write
        sink.uncertain = False
    except Exception as exc:
        log_failure(logger, "wait_reason.clear_failed", exc, include_error_text=False)
