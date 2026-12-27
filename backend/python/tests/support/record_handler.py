"""A ``RecordEventHandler`` over mock dependencies, for the unit tests and the messaging integration tests.

Shared from here rather than from a test module: the integration suites import only helpers that the
integration matrix rules list (``scripts/pr_changes.py``), and ``tests/support/`` is one of them.
"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from app.services.messaging.kafka.handlers.record import RecordEventHandler

__all__ = ["conditional_write_via", "make_record_handler"]


def conditional_write_via(provider: Any) -> AsyncMock:  # noqa: ANN401
    """A graph double's conditional write (``update_node_fields_if`` or ``update_node_fields_if_match``) whose conditions hold: it goes
    through the double's own ``update_node``, read at call time, so a test that watches the status writes sees it and a
    store that is down still raises."""

    async def write(key: str, collection: str, updates: dict[str, Any], conditions: Any, transaction: str | None = None, **_: Any) -> Any:  # noqa: ANN401
        return await provider.update_node(key, collection, updates)

    return AsyncMock(side_effect=write)


def make_record_handler(
    logger: Any = None,  # noqa: ANN401
    config_service: Any = None,  # noqa: ANN401
    event_processor: Any = None,  # noqa: ANN401
    producer: Any = None,  # noqa: ANN401
) -> RecordEventHandler:
    """Create a RecordEventHandler with mock dependencies."""
    logger = logger or MagicMock()
    if config_service is None:
        config_service = AsyncMock()
        # No Redis in unit tests: fail at once instead of dialling a mock host for seconds on every replay-set call.
        config_service.get_redis_config.side_effect = ConnectionError("no Redis in unit tests")
    event_processor = event_processor or MagicMock()
    producer = producer if producer is not None else AsyncMock()

    # Ensure event_processor has the nested objects the handler expects
    if not hasattr(event_processor, "graph_provider") or event_processor.graph_provider is None:
        event_processor.graph_provider = AsyncMock()
    elif not isinstance(event_processor.graph_provider, AsyncMock):
        event_processor.graph_provider = AsyncMock()
    for write in ("update_node_fields_if", "update_node_fields_if_match"):
        if write not in event_processor.graph_provider._mock_children:  # a test that set its own keeps it
            setattr(event_processor.graph_provider, write, conditional_write_via(event_processor.graph_provider))
    if not hasattr(event_processor, "processor") or event_processor.processor is None:
        event_processor.processor = MagicMock()
        event_processor.processor.indexing_pipeline = AsyncMock()
    # Mirrors EventProcessor's real default (None) — a bare MagicMock would
    # auto-vivify `.sink_orchestrator.entity_vector_store` as a truthy
    # MagicMock, which the handler would then try to `await` a method call
    # on. Tests that need entity-vector-store behaviour set this explicitly
    # afterwards via `handler.event_processor.sink_orchestrator = ...`.
    event_processor.sink_orchestrator = None
    # Same reason: no stage runtime unless a test binds one (an auto-vivified
    # MagicMock would be awaited). Tests that need it set it afterwards.
    if "stage_ingress" not in vars(event_processor) and isinstance(event_processor, MagicMock):
        event_processor.stage_ingress = None

    handler = RecordEventHandler(
        logger=logger,
        config_service=config_service,
        event_processor=event_processor,
        producer=producer,
    )
    # No Node in unit tests: a delete's conversation redaction is recorded, not sent.
    handler._redact_conversations = AsyncMock()
    return handler
