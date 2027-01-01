"""Producer decorator that sends the record-events cleanup events to the priority topic.

Deletes published to ``record-events`` share its lanes with indexing, so under a backlog a delete waits behind every
record queued before it, for hours. The priority topic (``record-events-priority``) is read by its own consumer, with the
same handler, on caps and lease pools the backlog cannot hold; these events take no parse, so they pass quickly.

Ordering. On ``record-events`` a delete was behind the index events of its record; here it can overtake them. That is
safe because each of these events is published after the graph change it cleans up after, and every consumer of an
overtaken event rereads the graph: an index event of a record that is gone or in the trash is dropped (the record
handler's not-found and in-trash checks); a vector delete keeps any virtual record a live record holds; a stored
document a record still lists is kept and retried. A run already past those reads when the delete lands is the race
that exists on any lane, and the orphan sweeps (``orphanVectorPoints``, the mapping sweep) cover it.

Wrapped around the broker producer in ``MessagingFactory.create_producer``, inside any lane decorator, so a lane stream
name (``record-events.3``) is recognised too. ``CLEANUP_EVENTS_PRIORITY_LANE=false`` turns it off.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, override

from app.config.constants.arangodb import EventTypes
from app.services.messaging.config import Topic
from app.services.messaging.interface.producer import IMessagingProducer

if TYPE_CHECKING:
    from logging import Logger

    from pydantic import JsonValue

    from app.core.envelope import EnvelopeRejected

CLEANUP_EVENT_TYPES = frozenset({
    EventTypes.DELETE_RECORD.value,
    EventTypes.BULK_DELETE_RECORDS.value,
    EventTypes.DELETE_CONNECTOR_EMBEDDINGS.value,
    EventTypes.DELETE_CONNECTOR_ENTITIES.value,
    EventTypes.SOFT_DELETE_RECORDS.value,
    EventTypes.DELETE_STORED_DOCUMENTS.value,
})

# A connector's cleanup, which the late-write sweep (app/connectors/services/late_write_sweep.py) sends again on every pass
# while the connector's delete is being swept. One refused for its age only is not lost work.
_SWEPT_EVENT_TYPES = frozenset({
    EventTypes.DELETE_CONNECTOR_EMBEDDINGS.value,
    EventTypes.DELETE_CONNECTOR_ENTITIES.value,
})

_BASE = Topic.RECORD_EVENTS.value
PRIORITY_TOPIC = Topic.RECORD_EVENTS_PRIORITY.value


def cleanup_lane_enabled() -> bool:
    return os.getenv("CLEANUP_EVENTS_PRIORITY_LANE", "true").strip().lower() not in ("false", "0", "no", "off")


def _is_record_events(topic: str) -> bool:
    if topic == _BASE:
        return True
    base, dot, lane = topic.rpartition(".")
    return bool(dot) and base == _BASE and lane.isdigit()


def cleanup_topic(topic: str, event_type: object) -> str:
    """The topic an event goes to: the priority topic for a cleanup event bound for ``record-events``."""
    return PRIORITY_TOPIC if event_type in CLEANUP_EVENT_TYPES and _is_record_events(topic) else topic


def log_envelope_rejected(logger: Logger, where: str, rejected: EnvelopeRejected) -> None:
    """The line of a message the indexing consumer drops because its envelope was refused: ERROR, or WARNING for a
    stale connector cleanup, which the late-write sweep sends again."""
    if rejected.reason == "stale" and rejected.event_type in _SWEPT_EVENT_TYPES:
        logger.warning(
            "Envelope rejected for %s: %s; the late-write sweep sends this cleanup again", where, rejected.describe(),
            stacklevel=2,
        )
        return
    logger.error("Envelope rejected for %s: %s", where, rejected.describe(), stacklevel=2)


class CleanupLaneProducer(IMessagingProducer):
    def __init__(self, inner: IMessagingProducer) -> None:
        self._inner = inner

    @property
    def inner(self) -> IMessagingProducer:
        return self._inner

    @override
    async def initialize(self) -> None:
        await self._inner.initialize()

    @override
    async def cleanup(self) -> None:
        await self._inner.cleanup()

    @override
    async def start(self) -> None:
        await self._inner.start()

    @override
    async def stop(self) -> None:
        await self._inner.stop()

    @override
    async def send_message(self, topic: str, message: dict[str, JsonValue], key: str | None = None) -> bool:
        return await self._inner.send_message(cleanup_topic(topic, message.get("eventType")), message, key=key)

    @override
    async def send_event(
        self, topic: str, event_type: str, payload: dict[str, JsonValue], key: str | None = None,
    ) -> bool:
        return await self._inner.send_event(
            topic=cleanup_topic(topic, event_type), event_type=event_type, payload=payload, key=key,
        )

    @override
    async def send_messages(
        self, topic: str, messages: list[tuple[str | None, dict[str, JsonValue]]],
    ) -> list[bool]:
        """One delegated call per destination, results in the caller's order."""
        grouped: dict[str, list[tuple[int, str | None, dict[str, JsonValue]]]] = {}
        for index, (key, message) in enumerate(messages):
            grouped.setdefault(cleanup_topic(topic, message.get("eventType")), []).append((index, key, message))
        if len(grouped) <= 1:
            return await self._inner.send_messages(next(iter(grouped), topic), messages)
        results = [False] * len(messages)
        for routed, entries in grouped.items():
            sent = await self._inner.send_messages(routed, [(k, m) for _i, k, m in entries])
            for (index, _k, _m), ok in zip(entries, sent, strict=False):
                results[index] = ok
        return results


__all__ = ["CLEANUP_EVENT_TYPES", "PRIORITY_TOPIC", "CleanupLaneProducer", "cleanup_lane_enabled", "cleanup_topic", "log_envelope_rejected"]
