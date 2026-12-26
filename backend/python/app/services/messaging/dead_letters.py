"""Keeping a message that a consumer on Redis Streams or Kafka is about to drop.

PostgreSQL keeps a dropped message itself (a ``dead`` row of ``platform.queue_deliveries``). On the other two brokers
the acknowledgement is the end of it, so the consumer calls :func:`keep_value` or :func:`keep_message` first. They do
nothing unless a plug-in provides a store under :data:`DEAD_LETTERS`.

A store that fails raises, and the consumer then does not acknowledge: the message is read again rather than lost.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from app.core.envelope import (
    WAIT_TOLERANT_EVENT_TYPES,
    EnvelopeRejected,
    ctx_of,
    decode_message,
    open_configured,
)
from app.plugins import get_capability

if TYPE_CHECKING:
    from app.services.messaging.config import StreamMessage

DEAD_LETTERS = "dead_letters"


@dataclass(frozen=True, slots=True)
class DeadLetter:
    """``id`` names the delivery, so keeping it again (an acknowledgement that failed) replaces it."""

    id: str
    org_id: str
    topic: str
    group: str
    event_type: str
    payload: dict[str, Any]
    reason: str
    attempts: int


class DeadLetterStore(Protocol):
    async def keep(self, letter: DeadLetter) -> None: ...


async def keep_message(
    topic: str, group: str, message_id: str, message: StreamMessage | None, *, reason: str, attempts: int
) -> None:
    """Keep a parsed message, unless it indexes a record: that record ends as failed, and retrying it is the way back."""
    if message is not None and message.eventType not in WAIT_TOLERANT_EVENT_TYPES:
        await _keep(topic, group, message_id, message, reason=reason, attempts=attempts)


async def _keep(topic: str, group: str, message_id: str, message: StreamMessage, *, reason: str, attempts: int) -> None:
    """Keep a message under its organisation: the signed one, or, where unsigned messages are accepted
    (``ENVELOPE_CTX_REQUIRED`` off), the one its payload names. One that names none cannot be shown to anybody and is not kept."""
    store: DeadLetterStore | None = get_capability(DEAD_LETTERS)  # type: ignore[assignment]
    if store is None:
        return
    ctx = ctx_of(message)
    if ctx is None or not ctx.org_id:
        return
    await store.keep(DeadLetter(
        id=hashlib.sha256(f"{topic}|{group}|{message_id}".encode()).hexdigest()[:24],
        org_id=ctx.org_id, topic=topic, group=group, event_type=message.eventType,
        # Without the consumers' own marks (retry count, not-before): sent again, it starts afresh.
        payload={k: v for k, v in message.payload.items() if not k.startswith("_")}, reason=reason, attempts=attempts,
    ))


async def keep_value(topic: str, group: str, message_id: str, value: object, *, reason: str, attempts: int) -> None:
    """As :func:`keep_message`, from the bytes on the broker. What the consumer would refuse as invalid or forged is not kept.

    An event that indexes a record is kept too: refused before a handler ran, it left its record waiting, not failed.
    """
    if get_capability(DEAD_LETTERS) is None:
        return
    from app.services.messaging.config import StreamMessage

    try:
        raw = decode_message(value.decode() if isinstance(value, bytes) else str(value))
        # ``admitted`` skips only the age check: a message dropped for its age is worth keeping, a forged one is not.
        opened = await open_configured(topic, raw, admitted=True)
        message = StreamMessage(**opened.message, org_ctx=opened.ctx)
    except (EnvelopeRejected, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        return
    # It serves the file as it was then: without it the handler reads what the source holds when this is sent again.
    message.payload.pop("signedUrl", None)
    await _keep(topic, group, message_id, message, reason=reason, attempts=attempts)
