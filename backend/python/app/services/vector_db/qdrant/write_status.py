"""Qdrant answers a waited write with a status. Only ``completed`` means the points are applied.

``wait_timeout`` (the server stopped waiting) and ``acknowledged`` (queued, not applied) come back as a normal response, so a client that
ignores the status treats a write the shard may still drop as stored. ``checked_write`` turns every other status into
``VectorWriteNotCompleted`` and counts each outcome by operation and status.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypeVar

from app.services.vector_db.models import VectorWriteNotCompleted
from app.telemetry.backend import METRICS_BACKEND

if TYPE_CHECKING:
    from collections.abc import Awaitable

T = TypeVar("T")

COMPLETED = "completed"
CLOCK_REJECTED = "clock_rejected"
UNKNOWN = "unknown"

# gRPC status 3 is ClockRejected; qdrant-client 1.20 has no REST model for it and raises this from the call itself.
_CLOCK_REJECTED_PREFIX = "invalid UpdateStatus model: "
_CLOCK_REJECTED_NUMBER = "3"

WRITE_STATUS = METRICS_BACKEND.counter(
    "pipeshub_vector_write_status_total",
    "Qdrant waited writes by operation and the status the server reported",
    ["op", "status"],
)


def _status_of(result: object) -> str:
    status = getattr(result, "status", None)
    status = getattr(status, "value", status)
    return status if isinstance(status, str) and status else UNKNOWN


def _is_clock_rejected(error: ValueError) -> bool:
    text = str(error)
    return text.startswith(_CLOCK_REJECTED_PREFIX) and text[len(_CLOCK_REJECTED_PREFIX):].strip() == _CLOCK_REJECTED_NUMBER


def require_completed(op: str, result: T) -> T:
    """``result`` (an ``UpdateResult`` or a list of them) when every status is ``completed``; otherwise raise."""
    results = result if isinstance(result, (list, tuple)) else [result]
    statuses = [_status_of(r) for r in results] or [UNKNOWN]
    for status in statuses:
        WRITE_STATUS.inc(op, status)
    for status in statuses:
        if status != COMPLETED:
            raise VectorWriteNotCompleted(op, status)
    return result


async def checked_write(op: str, call: Awaitable[T]) -> T:
    """Await a waited client write and require that the server completed it."""
    try:
        result = await call
    except ValueError as error:
        if not _is_clock_rejected(error):
            raise
        WRITE_STATUS.inc(op, CLOCK_REJECTED)
        raise VectorWriteNotCompleted(op, CLOCK_REJECTED) from error
    return require_completed(op, result)
