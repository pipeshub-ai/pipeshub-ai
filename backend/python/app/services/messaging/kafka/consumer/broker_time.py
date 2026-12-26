"""When a Kafka broker took a message, for the envelope's age check (``app.core.envelope.fresh_when_accepted``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.core.envelope import WAIT_TOLERANT_EVENT_TYPES, EnvelopeRejected
from app.utils.logging_fields import log_once

if TYPE_CHECKING:
    from logging import Logger

# ``ConsumerRecord.timestamp_type`` of a topic whose timestamps are the broker's own, set at append (LogAppendTime).
_LOG_APPEND_TIME = 1


def broker_time(message: Any) -> float | None:  # noqa: ANN401 - aiokafka ConsumerRecord
    """When the broker took the message, by the broker's own clock (epoch seconds). None on a topic that keeps the producer's
    timestamps (``CreateTime``, Kafka's default): the writer chooses those, so they prove nothing about a wait in the topic."""
    stamp = getattr(message, "timestamp", None)
    if getattr(message, "timestamp_type", None) != _LOG_APPEND_TIME or not isinstance(stamp, int) or stamp <= 0:
        return None
    return stamp / 1000.0


def warn_if_producer_time(logger: Logger, message: Any, rejected: EnvelopeRejected) -> None:  # noqa: ANN401 - aiokafka ConsumerRecord
    """Name the topic (at most once an hour) when a message was refused as stale and only the topic's setting kept its wait
    from being told."""
    if (
        rejected.reason == "stale" and rejected.event_type in WAIT_TOLERANT_EVENT_TYPES and broker_time(message) is None
        and log_once(f"kafka:producer-time:{message.topic}", 3600)
    ):
        logger.warning(
            "Topic %s keeps the producer's timestamps, so a message that only waited in it cannot be told from a "
            "stale one: set message.timestamp.type=LogAppendTime on the topic", message.topic,
        )
