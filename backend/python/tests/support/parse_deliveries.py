"""Drive one record's deliveries through the PostgreSQL consumer and the service-path parse, with scripted parse answers.

``deliveries`` is, for each delivery, the list of outcomes the parsing service gives its requests in order (an
``httpx.Response`` or an exception; the last entry repeats within a delivery). The last delivery's list repeats for
every later one. The handler is the real ``EventProcessor._orchestrate_via_services`` over a real ``ParsingClient``.
"""
from __future__ import annotations

import json
import logging
from contextlib import nullcontext
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
    RedisStreamsConfig,
)
from app.services.messaging.postgres.consumer import PgMessagingConsumer
from app.services.messaging.postgres.queue import Delivery
from app.services.parsing.client import ParsingClient
from tests.support.scripted_http import Script, install, response

LOGGER = logging.getLogger("parse-deliveries")
DRAINING = {"X-Parsing-Draining": "1", "Retry-After": "0"}
DRAINING_BODY = {"success": False, "error": {"code": "PARSE_DRAINING", "message": "stopping", "details": {}}}
OK_BODY = {"success": True, "block_container": {"blocks": [], "block_groups": []}, "provider_used": "default", "metadata": {}}


def marked() -> Any:  # noqa: ANN401
    return response(503, DRAINING, DRAINING_BODY)


def bare_503() -> Any:  # noqa: ANN401
    return response(503, {}, {"success": False, "error": {"code": "PARSE_FAILED", "message": "x", "details": {}}})


def ok() -> Any:  # noqa: ANN401
    return response(200, body=OK_BODY)


class _Secrets:
    async def get_config(self, key: str, **kwargs: Any) -> dict[str, str]:  # noqa: ANN401
        return {"scopedJwtSecret": "scoped-secret-for-tests"}


async def drive(
    deliveries: list[list[Any]],
    *,
    tracker: Any = None,  # noqa: ANN401
    max_deliveries: int = 60,
    file_content: bytes = b"%PDF-1.7 small",
    parse_error: BaseException | None = None,
    content_rev: str | None = None,
) -> dict[str, Any]:
    from app.services.messaging.worker_loop import WorkerLoop
    from tests.unit.events.test_orchestrator_flow import (
        _indexing_sink,
        _make_event_processor,
    )

    client = ParsingClient(service_url="http://fake-parsing:8092", max_retries=2, retry_delay=0.0, config_service=_Secrets())
    if parse_error is not None:
        # A parsing client that raises this error as it is (built by the caller from whatever the build offers).
        client = MagicMock(circuit_open=False, parse=AsyncMock(side_effect=parse_error))
    processor = _make_event_processor(parsing_client=client, extraction_client=MagicMock(), sink_orchestrator=_indexing_sink())
    processor._persist_parsing_completed = AsyncMock()  # type: ignore[method-assign]
    processor.drain_requeue_tracker = tracker  # by attribute: inert on a build that does not read it
    scripts: list[Script] = []
    done = {"indexed": False}

    async def handler(_message: Any) -> Any:  # noqa: ANN401
        outcomes = deliveries[min(len(scripts), len(deliveries) - 1)]
        script = Script(*outcomes)
        scripts.append(script)
        with (install(client, script) if parse_error is None else nullcontext()), patch("app.services.base_client.asyncio.sleep", new=AsyncMock()):
            async for _ in processor._orchestrate_via_services(
                record_id="r1", org_id="org-1", virtual_record_id="v-1", record_name="d.pdf",
                mime_type="application/pdf", extension="pdf", event_type="newRecord", prev_virtual_record_id=None,
                file_content=file_content, content_rev=content_rev,
            ):
                pass
        done["indexed"] = True
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="r1"))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="r1"))

    worker = WorkerLoop(LOGGER, thread_name="parse-deliveries")
    nacks: list[dict[str, Any]] = []
    try:
        consumer = PgMessagingConsumer(LOGGER, RedisStreamsConfig(topics=["t"], group_id="g"), indexing=True, worker=worker)
        consumer.message_handler = handler  # type: ignore[assignment]
        consumer.queue = MagicMock(dead=AsyncMock(return_value=True), ack=AsyncMock(return_value=True), nack=AsyncMock(return_value=True))
        value = json.dumps({
            "eventType": "newRecord", "payload": {"recordId": "r1", "extension": "pdf", "mimeType": "application/pdf"},
            "requestId": "req", "orgId": "org-1",
        })
        attempts, counted = 1, 0
        for _ in range(max_deliveries):
            before = consumer.queue.nack.await_count
            await consumer._settle(Delivery(topic="t", message_id=1, attempts=attempts, value=value, key=None))
            if consumer.queue.dead.await_count or done["indexed"] or consumer.queue.nack.await_count == before:
                break
            call = consumer.queue.nack.await_args
            refund = bool(call.kwargs.get("refund"))
            nacks.append({"delay_s": float(call.args[2]), "refund": refund})
            if not refund:  # a claim counts an attempt; a refund gives it back
                attempts += 1
                counted += 1
        reason = consumer.queue.dead.await_args.args[2] if consumer.queue.dead.await_count else None
    finally:
        worker.stop()
    return {
        "indexed": done["indexed"],
        "failed": reason is not None,
        "reason": reason,
        "deliveries": len(scripts),
        "sends": [len(s.requests) for s in scripts],
        "total_sends": sum(len(s.requests) for s in scripts),
        "nacks": nacks,
        "counted_nacks": counted,
        "breaker_failures": client.circuit_breaker._consecutive_failures,
        "breaker_open": client.circuit_breaker.is_open,
    }


async def one_delivery(
    outcomes: list[Any],
    *,
    tracker: Any = None,  # noqa: ANN401
    client_kwargs: dict[str, Any] | None = None,
    record_budget: float | None = None,
    file_content: bytes = b"%PDF-1.7 small",
    parse_error: BaseException | None = None,
) -> BaseException | None:
    """One delivery's parse; the error it raises (None when it parsed)."""
    from tests.unit.events.test_orchestrator_flow import (
        _indexing_sink,
        _make_event_processor,
    )

    kwargs = {"max_retries": 2, "retry_delay": 0.0, **(client_kwargs or {})}
    client = ParsingClient(service_url="http://fake-parsing:8092", config_service=_Secrets(), **kwargs)
    if parse_error is not None:
        client = MagicMock(circuit_open=False, parse=AsyncMock(side_effect=parse_error))
    processor = _make_event_processor(parsing_client=client, extraction_client=MagicMock(), sink_orchestrator=_indexing_sink())
    processor._persist_parsing_completed = AsyncMock()  # type: ignore[method-assign]
    processor.drain_requeue_tracker = tracker
    script = Script(*outcomes)
    budget = patch("app.services.parsing.client.messaging_env") if record_budget is not None else nullcontext()
    with (install(client, script) if parse_error is None else nullcontext()), patch("app.services.base_client.asyncio.sleep", new=AsyncMock()), budget as env:
        if record_budget is not None:
            env.record_processing_timeout_for.return_value = record_budget
        try:
            async for _ in processor._orchestrate_via_services(
                record_id="r1", org_id="org-1", virtual_record_id="v-1", record_name="d.pdf",
                mime_type="application/pdf", extension="pdf", event_type="newRecord", prev_virtual_record_id=None,
                file_content=file_content,
            ):
                pass
        except Exception as exc:
            exc.sends = len(script.requests)  # type: ignore[attr-defined]
            return exc
    return None
