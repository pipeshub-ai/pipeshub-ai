"""What the broker wrappers announce: ``message.published`` and ``message.consumed``.

Called from the places every message passes: the producers' send methods and the
end of a consumer's delivery (``message_log``). The facts are the topic, a
bounded message type, how it ended and why (a reason and an error class, never an
error's text) and how long it took. Never a payload or a key.
"""

from __future__ import annotations

import math
import re
import threading
import time

from app import platform_events

UNKNOWN = "unknown"
OTHER = "other"
MAX_MESSAGE_TYPES = 200

# An event type is a short name set by code (newRecord, connector.sync.started). Anything else is data.
_TYPE_SHAPE = re.compile(r"[A-Za-z][A-Za-z0-9_.:-]{0,63}")
# A reason is a snake_case name set by code (terminal, attempts_exhausted). Anything else is text.
_REASON_SHAPE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_types: set[str] = set()
_types_lock = threading.Lock()


def message_type(value: object) -> str:
    """The message's ``eventType`` as a value from a bounded set: ``unknown`` without one, ``other`` for a
    value that is not a short name or once ``MAX_MESSAGE_TYPES`` distinct ones were seen."""
    if not isinstance(value, str) or not value:
        return UNKNOWN
    if value in _types:
        return value
    if not _TYPE_SHAPE.fullmatch(value):
        return OTHER
    with _types_lock:
        if len(_types) >= MAX_MESSAGE_TYPES and value not in _types:
            return OTHER
        _types.add(value)
    return value


def type_of(message: object) -> str:
    return message_type(message.get("eventType")) if isinstance(message, dict) else UNKNOWN


def lag_ms(published_at_ms: object, not_before: object = None) -> int | None:
    """Milliseconds since the message could first be delivered, when the broker gave a timestamp: since that timestamp, or since
    ``not_before`` (a payload's ``_retry_not_before``, epoch seconds) when that is later. A planned wait is not a slow broker."""
    if isinstance(published_at_ms, bool) or not isinstance(published_at_ms, (int, float)) or published_at_ms <= 0:
        return None
    now = time.time() * 1000
    due = now - published_at_ms
    try:
        since_not_before = now - float(not_before or 0) * 1000  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        since_not_before = due
    # A malformed time (NaN, inf) is no planned wait, as in the consumers.
    return max(0, int(min(due, since_not_before) if math.isfinite(since_not_before) else due))


def stream_entry_ms(entry_id: object) -> int | None:
    """The millisecond time a Redis stream entry id (``<ms>-<seq>``) starts with."""
    if isinstance(entry_id, bytes):
        entry_id = entry_id.decode("ascii", "replace")
    head = str(entry_id).split("-", 1)[0]
    return int(head) if head.isdigit() else None


def published(broker: str, topic: str, message: object, *, ok: bool, started: float) -> None:
    """One message was handed to the broker (``ok``) or the broker did not take it. ``started``: ``time.perf_counter()`` before the send."""
    if not platform_events.has_listeners("message.published"):
        return
    platform_events.emit(
        "message.published",
        broker=broker,
        topic=topic,
        message_type=type_of(message),
        outcome="success" if ok else "failure",
        duration_seconds=time.perf_counter() - started,
    )


def end_reason(value: object) -> str | None:
    """Why a delivery ended as it did, as its end line says it: a short name set by code (``attempts_exhausted``). ``None``
    without one, ``other`` for anything that is not such a name."""
    if not isinstance(value, str) or not value:
        return None
    return value if _REASON_SHAPE.fullmatch(value) else OTHER


def consumed(
    broker: str, topic: str, event_type: object, *, outcome: str, duration_seconds: float, lag: int | None,
    reason: object = None, error_class: str | None = None,
) -> None:
    """One delivery ended. ``outcome``: success, skipped, requeued (handed back to wait, no attempt used), retry or dead_letter.
    ``reason`` and ``error_class`` (``app.utils.error_class``) are those of its end line, when it has them; never an error's text."""
    if not platform_events.has_listeners("message.consumed"):
        return
    platform_events.emit(
        "message.consumed",
        broker=broker,
        topic=topic,
        message_type=message_type(event_type),
        outcome=outcome,
        duration_seconds=duration_seconds,
        lag_ms=lag,
        reason=end_reason(reason),
        error_class=error_class,
    )
