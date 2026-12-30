"""What happens to a message when a consumer gives up on it.

The rule this module exists to enforce: a message is never abandoned silently.
Whenever a consumer discards a message it must first tell the
``AbandonedMessageSink``, so whatever the message referred to is left in a
terminal, visible state instead of sitting in a status nothing ever revisits.

Without that, a discarded record event left its record on the status it was
created with — QUEUED — which neither the stale-record scan (IN_PROGRESS only)
nor the inactive-connector sweep looks at, so the record waited for ever. The
only log line named the broker's message id, which is unresolvable once the
entry is gone, so there was no way to tell afterwards which records were lost.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

from pydantic import ValidationError

from app.config.constants.arangodb import EventTypes
from app.core.envelope import EnvelopeRejected, ctx_of, open_stream_message
from app.core.org_context import bind_optional
from app.services.messaging.config import StreamMessage
from app.utils.error_class import error_text

if TYPE_CHECKING:
    from logging import Logger


@runtime_checkable
class AbandonedMessageSink(Protocol):
    """Notified when a consumer abandons a message for good.

    Implemented by whoever owns the state the message refers to — for record
    events that is ``RecordEventHandler``, which puts the record into a terminal
    status. Consumers depend on this protocol rather than on records, so they
    stay broker-generic and domain-free.
    """

    async def on_message_abandoned(
        self,
        message: StreamMessage | None,
        *,
        reason: str,
        attempts: int,
        user_reason: str | None = None,
    ) -> None:
        """Handle a message that will never be processed.

        ``message`` is ``None`` when the envelope could not even be parsed.
        ``reason`` is the consumer's own account, for logs. ``user_reason``,
        when the consumer has one, is written for people and is what the
        record keeps; without it the sink stores its generic text.
        Implementations must not raise: abandonment happens on the way to an
        acknowledgement that has to go through regardless.
        """
        ...

    async def keep_refused_delete(self, message: StreamMessage) -> None:
        """Save what a ``deleteRecord`` refused for its age still has to remove. Raises when it cannot be saved."""
        ...


async def notify_abandoned(
    sink: AbandonedMessageSink | None,
    logger: Logger,
    message: StreamMessage | None,
    *,
    reason: str,
    attempts: int,
    user_reason: str | None = None,
) -> None:
    """Tell the sink a message is being given up on, without ever raising.

    Every caller is on its way to an acknowledgement it cannot skip — leaving
    the entry pending because the notification failed would stall the consumer,
    which is worse than the missing status write. So the failure is logged
    loudly and swallowed.
    """
    if sink is None:
        return
    try:
        # The handler that failed ran under the message's org, which is gone by now: the sink reads the record, so it needs it again.
        with bind_optional(ctx_of(message) if message is not None else None):
            if user_reason is None:
                # A sink written before ``user_reason`` existed (another edition's, a test's) still takes this call.
                await sink.on_message_abandoned(message, reason=reason, attempts=attempts)
            else:
                await sink.on_message_abandoned(message, reason=reason, attempts=attempts, user_reason=user_reason)
    except Exception as e:
        logger.error(
            "Failed to record abandonment of a message (%s): %s",
            reason,
            error_text(e),
            exc_info=True,
        )


async def keep_stale_delete(
    sink: AbandonedMessageSink | None, topic: str, raw: object, refused: EnvelopeRejected
) -> None:
    """Hand the sink a ``deleteRecord`` refused only for its age: the record is gone, so nothing else names what it left.

    The age is waived for this read alone; a message that is also malformed or of another organisation is not handed over.
    A failure to save it raises, so the message is read again instead of being settled.
    """
    if sink is None or refused.reason != "stale" or refused.event_type != EventTypes.DELETE_RECORD.value:
        return
    try:
        message = await open_stream_message(topic, raw, StreamMessage, admitted=True)
    except (EnvelopeRejected, ValidationError, TypeError):
        return
    with bind_optional(ctx_of(message)):
        await sink.keep_refused_delete(message)


def describe_message(message: StreamMessage | None) -> str:
    """Short identifier for logs: the record the message is about, if any.

    Dead-letter logs carried only the broker's own message id, which cannot be
    resolved back to a record once the entry is gone.
    """
    if message is None:
        return "record=<unparseable>"
    payload = message.payload or {}
    record_id = payload.get("recordId")
    if record_id:
        return f"record={record_id} event={message.eventType}"
    return f"record=<none> event={message.eventType}"
