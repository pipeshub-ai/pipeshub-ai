"""``recordIndexed`` on ``entity-events`` (MEM-V2-CIT-3b): a record finished indexing, so Node re-checks the memory
citations that cite it (design 3.14, "a record event → the citations of that record").

Published by the indexer after the COMPLETED write, ids only, keyed by org, and only for an org with the agent harness
on (memories exist only there). Never fails the run: the record is indexed either way, and Node's budgeted sweep is the
backstop for an event that is lost.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from app.core.org_context import spawn_in_request
from app.services.featureflag.platform_settings import is_agent_harness_on
from app.utils import error_class
from app.utils.time_conversion import get_epoch_timestamp_in_ms

ENTITY_EVENTS_TOPIC = "entity-events"
RECORD_INDEXED = "recordIndexed"
#: How long a publish may take, off the record's path. Past it the event is given up: the sweep covers the record.
PUBLISH_TIMEOUT_S = 10.0

logger = logging.getLogger(__name__)


class MessageProducer(Protocol):
    async def send_message(self, topic: str, message: dict[str, Any], key: str | None = None) -> bool: ...


ProducerSource = Callable[[], Awaitable[MessageProducer | None]]

# The process's producer source; None until the indexing service installs one (tests and other services: no events).
_state: dict[str, ProducerSource | None] = {"producer": None}


def install_record_indexed_events(producer: ProducerSource | None) -> None:
    _state["producer"] = producer


def record_indexed_message(org_id: str, record_id: str) -> dict[str, Any]:
    return {"eventType": RECORD_INDEXED, "payload": {"orgId": org_id, "recordId": record_id}, "timestamp": get_epoch_timestamp_in_ms()}


# Publishes in flight: the event loop keeps only weak references to tasks.
_in_flight: set[asyncio.Task] = set()


def publish_record_indexed_later(org_id: str | None, record_id: str, config_service: Any) -> None:  # noqa: ANN401
    """Starts the publish and returns at once: the record's index never waits for the broker. Bounded by
    ``PUBLISH_TIMEOUT_S``. Runs in a copy of the caller's context, so the harness flag read is the record's org's."""
    if _state["producer"] is None or not org_id:
        return

    async def bounded() -> None:
        try:
            await asyncio.wait_for(publish_record_indexed(org_id, record_id, config_service), PUBLISH_TIMEOUT_S)
        except TimeoutError:
            logger.warning(
                "citation_verify.indexed_event_not_published",
                extra={"org_id": org_id, "record_id": record_id, "reason": "timeout"},
            )

    task = spawn_in_request(bounded(), name="record-indexed-event")
    _in_flight.add(task)
    task.add_done_callback(_in_flight.discard)


async def publish_record_indexed(org_id: str | None, record_id: str, config_service: Any) -> None:  # noqa: ANN401
    """Call under the record's org (the harness flag is the org's). Never raises."""
    source = _state["producer"]
    if source is None or not org_id:
        return
    try:
        if not await is_agent_harness_on(config_service):
            return
        producer = await source()
        sent = producer is not None and await producer.send_message(
            ENTITY_EVENTS_TOPIC, record_indexed_message(org_id, record_id), key=org_id,
        )
    except Exception as exc:
        error_class.log_failure(
            logger, "citation_verify.indexed_event_not_published", exc, level=logging.WARNING,
            include_error_text=False, org_id=org_id, record_id=record_id,
        )
        return
    if not sent:
        logger.warning(
            "citation_verify.indexed_event_not_published", extra={"org_id": org_id, "record_id": record_id, "reason": "not_sent"},
        )


def lazy_producer(config_service: Any, log: logging.Logger) -> ProducerSource:  # noqa: ANN401
    """One broker producer for the process, made on the first event (a process that indexes nothing for a harness org
    never connects one)."""
    import contextlib

    from app.services.messaging.config import get_message_broker_type
    from app.services.messaging.messaging_factory import MessagingFactory
    from app.services.messaging.utils import MessagingUtils

    made: dict[str, MessageProducer] = {}
    lock = asyncio.Lock()

    async def source() -> MessageProducer | None:
        if "producer" in made:
            return made["producer"]
        async with lock:
            if "producer" not in made:
                config = await MessagingUtils.create_producer_config_from_service(config_service, "record_indexed_events")
                producer = MessagingFactory.create_producer(broker_type=get_message_broker_type(), logger=log, config=config)
                try:
                    await producer.initialize()
                except BaseException:
                    # A start that failed, or was cut by the publish's timeout, leaves no half-started producer behind:
                    # the next publish makes a fresh one (QA-CIT3b3-8).
                    with contextlib.suppress(Exception):
                        await asyncio.shield(producer.cleanup())
                    raise
                made["producer"] = producer
        return made["producer"]

    return source
