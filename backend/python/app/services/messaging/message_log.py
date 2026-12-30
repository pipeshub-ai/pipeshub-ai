"""One delivery of one broker message: its log context and its one ``message.end`` line
(contract: docs/logging.md, "Messaging consumers").

- The consume loop wraps each delivery in :func:`delivery`, which binds ``topic`` and ``message_id``.
- The parse step calls :func:`bind_envelope` (the producer's request id and claimed org, unverified),
  then :func:`bind_opened` once the envelope is verified (the OrgContext, ``event_type``, the payload's
  ``record_id`` and ``connector_id``). Both raise outside a delivery: the OrgContext is the handler's
  trust boundary, so a caller that forgot the delivery must not run the handler with no org.
- Inner layers :func:`note` what they learned; only the decision sites call :func:`end`, after the
  broker call returns. A delivery that exits without ``end`` is ended as a retry (``cancelled`` on
  cancellation): an un-acked entry stays pending and an uncommitted offset is read again.
- The indexing consumers use :func:`bound_message`: the same binding, no end line (theirs is the
  indexing summary).
- A delivery opened with its ``broker`` is also announced as the ``message.consumed`` platform event when
  it ends, with the lag the broker's own timestamp (``published_at_ms``) gives.
"""

import asyncio
import logging
import time
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from app.core import org_context
from app.core.envelope import ctx_of
from app.services.messaging import broker_events
from app.utils.error_class import classify_error, log_failure, logged_level
from app.utils.logging_fields import log_event, log_fields
from app.utils.request_context import (
    RequestContext,
    bind_context,
    context_from_envelope,
    reset_context,
)

EVENT_END = "message.end"


@dataclass(slots=True)
class _Delivery:
    """One open delivery. A task started inside it copies a context that points at this same object, so
    only the consumer's decision sites call :func:`end`: anything else may only :func:`note`."""

    logger: logging.Logger
    stack: ExitStack
    facts: dict[str, object]
    started: float = field(default_factory=time.perf_counter)
    ended: bool = False
    # for the ``message.consumed`` event only; never on the log line
    broker: str | None = None
    topic: str = ""
    lag_ms: int | None = None
    event_type: object = None


_current: ContextVar[_Delivery | None] = ContextVar("message_delivery", default=None)


@contextmanager
def delivery(
    logger: logging.Logger,
    *,
    topic: str,
    message_id: str,
    attempt: int | None = None,
    broker: str | None = None,
    published_at_ms: object = None,
) -> Iterator[None]:
    """One delivery of one message. ``attempt`` is this delivery's number when the caller knows it
    (1 for a new read); a decision site can say it later with :func:`note` or :func:`end`.
    ``broker`` (kafka, redis) and the broker's own timestamp of the message, when the caller has them."""
    with ExitStack() as stack:
        stack.enter_context(log_fields(topic=topic, message_id=message_id))
        current = _Delivery(
            logger, stack, {"attempt": attempt}, broker=broker, topic=topic, lag_ms=broker_events.lag_ms(published_at_ms)
        )
        token = _current.set(current)
        try:
            yield
        except asyncio.CancelledError as e:
            _end(current, "retry", reason="cancelled", exc=e)
            raise
        except BaseException as e:
            _end(current, "retry", reason="exception", exc=e)
            raise
        else:
            _end(current, "retry", reason=current.facts.get("reason") or "exception")
        finally:
            _current.reset(token)


def bind_envelope(envelope: dict[str, Any]) -> None:
    """The producer's request id and claimed org, for the rest of the delivery. Unverified: a
    correlation id, and the org lines show until :func:`bind_opened` binds the verified one."""
    _open().stack.callback(reset_context, bind_context(context_from_envelope(envelope)))


def bind_opened(org: org_context.OrgContext | None, message: Mapping[str, object]) -> None:
    """After verification: the OrgContext (None stays unbound and fails closed) and the message's ids."""
    current = _open()
    current.event_type = message.get("eventType")
    current.stack.enter_context(org_context.bind_optional(org))
    current.stack.enter_context(log_fields(**_ids(message.get("eventType"), message.get("payload"))))


def note(**facts: object) -> None:
    """What an inner layer learned, for the end line: ``reason``, ``code``, ``size_bytes``, ``attempt``,
    ``exc``, or ``outcome="skipped"`` for an ack that did no work. No-op outside a delivery."""
    current = _current.get()
    if current is not None and not current.ended:
        current.facts.update(facts)


def why(default: str) -> str:
    """What this delivery noted about its failure: the reason and the error's class, never its text."""
    current = _current.get()
    facts = current.facts if current is not None else {}
    exc = facts.get("exc")
    return ": ".join(p for p in (_str(facts.get("reason")) or default, type(exc).__name__ if exc else None) if p)


def end(disposition: str, **facts: object) -> None:
    """Write ``message.end`` once: ``disposition`` is ``ack``, ``retry`` or ``dead_letter``. Later
    calls, and calls outside a delivery, do nothing."""
    current = _current.get()
    if current is not None:
        _end(current, disposition, **facts)


@contextmanager
def bound_message(message: Any, root: RequestContext | None = None) -> Iterator[None]:  # noqa: ANN401 - a parsed StreamMessage, or None
    """The same root, org and ids as a delivery binds, for a block with no ``message.end``. ``root``: the context the
    delivery already ran in, when there is one (an envelope with no request id would get a fresh root here)."""
    if message is not None:
        root = root or context_from_envelope({"requestId": message.requestId, "orgId": message.orgId})
    with ExitStack() as stack:
        if root is not None:  # also for a message that could not be read: its line keeps the delivery's root
            stack.callback(reset_context, bind_context(root))
        if message is not None:
            stack.enter_context(org_context.bind_optional(ctx_of(message)))
            stack.enter_context(log_fields(**_ids(message.eventType, message.payload)))
        yield


def _open() -> _Delivery:
    current = _current.get()
    if current is None or current.ended:
        raise RuntimeError("message_log: bind inside an open message_log.delivery()")
    return current


def _ids(event_type: object, payload: object) -> dict[str, str | None]:
    payload = payload if isinstance(payload, Mapping) else {}
    return {
        "event_type": _str(event_type),
        "record_id": _str(payload.get("recordId")),
        "connector_id": _str(payload.get("connectorId")),
    }


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _level(disposition: str, error_class: str | None) -> int:
    if disposition == "ack" or error_class == "cancelled":
        return logging.INFO
    if disposition == "dead_letter":
        return logging.ERROR  # acknowledged and dropped: nothing else records it
    # Read again: a WARNING whatever the class. If every attempt fails, the dead-letter line is the ERROR.
    return logging.WARNING


def _quotes_input(exc: BaseException) -> bool:
    """A pydantic error anywhere in the chain: its text quotes the payload's values."""
    seen: set[int] = set()
    link: BaseException | None = exc
    while link is not None and id(link) not in seen:
        if isinstance(link, ValidationError):
            return True
        seen.add(id(link))
        link = link.__cause__ or link.__context__
    return False


def _end(current: _Delivery, disposition: str, **overrides: object) -> None:
    if current.ended:
        return
    current.ended = True
    facts = {**current.facts, **overrides}
    current.facts.clear()  # a task that copied the context must not keep the exception alive
    exc = facts.pop("exc", None)
    skipped = facts.pop("outcome", None)
    fields = {
        "outcome": (skipped or "success") if disposition == "ack" else "failure",
        "disposition": disposition,
        **facts,
        "duration_ms": round((time.perf_counter() - current.started) * 1000),
    }
    cls = classify_error(exc) if isinstance(exc, BaseException) else None
    if current.broker is not None:
        broker_events.consumed(
            current.broker,
            current.topic,
            current.event_type,
            outcome=str(fields["outcome"]) if disposition == "ack" else disposition,
            duration_seconds=time.perf_counter() - current.started,
            lag=current.lag_ms,
            reason=fields.get("reason"),
            error_class=cls,
        )
    if not isinstance(exc, BaseException):
        log_event(current.logger, EVENT_END, level=_level(disposition, None), **fields)
        return
    level = _level(disposition, cls)
    prior = logged_level(exc)
    if prior is not None and prior >= level:
        # The handler logged it (with any stack) at this level or higher: keep this line's level, add no text.
        log_event(current.logger, EVENT_END, level=level, error_class=cls, error_type=type(exc).__name__, **fields)
        return
    log_failure(
        current.logger, EVENT_END, exc, level=level, error_class=cls,
        include_error_text=fields.get("reason") != "unparseable" and not _quotes_input(exc), **fields,
    )


class LoopFailures:
    """Failures of a consume loop that sleeps briefly and reads again: each one a WARNING with its type, and one ERROR
    every ``ERROR_EVERY`` in a row (about half a minute of a broker or store that stays down). A pause of
    ``STREAK_GAP_S`` without a failure starts the count again."""

    ERROR_EVERY = 30
    STREAK_GAP_S = 10.0

    def __init__(self, logger: logging.Logger) -> None:
        self.logger = logger
        self.consecutive = 0
        self._last = float("-inf")

    def failed(self, exc: BaseException, *, retry_in_s: float) -> None:
        now = time.monotonic()
        self.consecutive = self.consecutive + 1 if now - self._last < self.STREAK_GAP_S else 1
        self._last = now
        level = logging.ERROR if self.consecutive % self.ERROR_EVERY == 0 else logging.WARNING
        fields = {"consecutive": self.consecutive, "retry_in_s": retry_in_s}
        prior = logged_level(exc)
        if prior is not None and prior >= level:
            # A delivery already wrote this failure at this level or higher: the loop's line keeps its level, without the text.
            log_event(self.logger, "consumer.loop_failed", level=level, error_class=classify_error(exc),
                      error_type=type(exc).__name__, **fields)
            return
        log_failure(self.logger, "consumer.loop_failed", exc, level=level, include_error_text=not _quotes_input(exc),
                    stacklevel=2, **fields)

