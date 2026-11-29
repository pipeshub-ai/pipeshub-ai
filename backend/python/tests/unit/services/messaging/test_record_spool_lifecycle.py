"""A record's spool file belongs to its run: released, synchronously, however the run ends, and never in the payload."""
from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.events.events import DedupDecision, EventProcessor
from app.services.messaging.config import (
    IndexingEvent,
    PipelineEvent,
    PipelineEventData,
)
from app.utils import spool as sp
from tests.unit.modules.parsers.real_files.new_type_harness import (
    LOGGER,
    _record,
    _Store,
    processor,
)
from tests.unit.services.messaging.spool_support import serve, spool, spool_files  # noqa: F401
from tests.unit.services.messaging.test_record_handler import _make_handler

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

BODY = b"q" * (300 * 1024)


def build(spool_: sp.RecordSpool, on_event: object) -> tuple:
    """The real handler with a download that answers a spool handle, and ``on_event`` standing for the pipeline."""
    store = _Store(_record("pdf", "application/pdf", "Sample.pdf"))
    ep = EventProcessor(LOGGER, processor(store, [], []), store.provider, MagicMock())
    ep.sink_orchestrator = None
    ep.stage_ingress = None
    handler = _make_handler(logger=LOGGER, event_processor=ep)
    handler.event_processor.graph_provider = store.provider
    handles: list[sp.SpoolHandle] = []

    async def download(**_kwargs: object) -> sp.SpoolHandle:
        handle = spool_.open_handle(len(BODY))
        handle.write(BODY)
        handle.close_writer()
        handles.append(handle)
        return handle

    payload = {
        "recordId": "r1", "orgId": "org-1", "virtualRecordId": "vr1", "connectorId": "conn-1",
        "recordName": "Sample.pdf", "extension": "pdf", "mimeType": "application/pdf", "version": 1,
        "signedUrl": "https://example.invalid/f", "is_final_failure": False,
    }
    patches = [
        patch.object(handler, "_download_from_signed_url", side_effect=download),
        patch.object(ep, "on_event", side_effect=on_event),
        patch.object(ep, "_check_duplicate_by_md5", new_callable=AsyncMock,
                     return_value=DedupDecision(virtual_record_id=None, skip_indexing=False)),
    ]
    return handler, payload, handles, patches


async def hang_after_one_event(_data: dict, spool_handle: sp.SpoolHandle | None = None) -> AsyncIterator[PipelineEvent]:
    yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="r1"))
    await asyncio.Event().wait()


async def hang(data: dict, spool_handle: sp.SpoolHandle | None = None) -> AsyncIterator[PipelineEvent]:
    entered.set()
    await asyncio.Event().wait()
    yield  # pragma: no cover


entered = asyncio.Event()


async def test_success_releases_the_file_and_the_reservation(spool) -> None:  # noqa: F811
    async def finish(data: dict, spool_handle: sp.SpoolHandle | None = None) -> AsyncIterator[PipelineEvent]:
        # The parse gets the file, not its bytes: the handle is an argument of its own and the payload holds no buffer.
        assert spool_handle is not None and spool_handle.read_bytes() == BODY
        assert "buffer" not in data["payload"]
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="r1"))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="r1"))

    handler, payload, handles, patches = build(spool, finish)
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        async for _ in handler.process_event("newRecord", payload):
            pass
    assert len(handles) == 1 and handles[0].released
    assert spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_a_failing_pipeline_releases_the_file(spool) -> None:  # noqa: F811
    async def boom(_data: dict, spool_handle: sp.SpoolHandle | None = None) -> AsyncIterator[PipelineEvent]:
        raise RuntimeError("parse failed")
        yield  # pragma: no cover

    handler, payload, handles, patches = build(spool, boom)
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with pytest.raises(RuntimeError):
            async for _ in handler.process_event("newRecord", payload):
                pass
    assert handles[0].released and spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_timeout_releases_spool(spool) -> None:  # noqa: F811
    """The deadline passes while the pipeline holds the record: the file is gone when the timeout surfaces."""
    handler, payload, handles, patches = build(spool, hang)
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.3):
                async for _ in handler.process_event("newRecord", payload):
                    pass
    assert handles[0].released and spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_release_survives_cancel_and_generator_exit(spool) -> None:  # noqa: F811
    # Cancellation while the pipeline holds the record.
    handler, payload, handles, patches = build(spool, hang)
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)

        async def consume() -> None:
            async for _ in handler.process_event("newRecord", payload):
                pass

        entered.clear()
        task = asyncio.create_task(consume())
        await asyncio.wait_for(entered.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert handles[0].released and spool_files(spool) == []

    # The consumer closes the generator (GeneratorExit) while it is suspended at a yielded event.
    handler, payload, handles, patches = build(spool, hang_after_one_event)
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        gen = handler.process_event("newRecord", payload)
        async for event in gen:
            if event.event == IndexingEvent.PARSING_COMPLETE:
                break
        await gen.aclose()
    assert handles[0].released and spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_the_handle_is_never_in_the_payload(spool) -> None:  # noqa: F811
    """The handle rides as the handler's own variable: the payload (and so any republish of it) never holds it."""
    seen_payloads: list[dict] = []

    async def look(data: dict, spool_handle: sp.SpoolHandle | None = None) -> AsyncIterator[PipelineEvent]:
        assert spool_handle is not None  # it reaches the parse, as an argument
        seen_payloads.append(dict(data["payload"]))
        assert not any(isinstance(v, sp.SpoolHandle) for v in data.values())  # nor in the event around it
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="r1"))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="r1"))

    handler, payload, _handles, patches = build(spool, look)
    before = json.dumps(payload, sort_keys=True)
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        async for _ in handler.process_event("newRecord", payload):
            pass
    assert json.dumps(payload, sort_keys=True) == before
    for seen_payload in seen_payloads:
        assert not any(isinstance(v, sp.SpoolHandle) for v in seen_payload.values())
        assert "buffer" not in seen_payload
        json.dumps(seen_payload)  # as the consumer republishes it


def connector_stream(handler, payload: dict, patches: list, result: object) -> None:
    """Make the run take the connector-stream download: no signed URL, ``make_api_call`` answers *result*."""
    payload.pop("signedUrl")
    endpoints = {"connectors": {"endpoint": "http://connector.invalid"}}
    handler.config_service.get_config = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda key, *_a, **_k: endpoints if "endpoints" in key else None,
    )
    call = AsyncMock(side_effect=result) if isinstance(result, BaseException) else AsyncMock(return_value=result)
    patches.append(patch("app.services.messaging.kafka.handlers.record.make_api_call", call))
    patches.append(patch("app.services.messaging.kafka.handlers.record.generate_jwt", AsyncMock(return_value="jwt")))


async def test_the_connector_stream_download_is_released_like_the_signed_url_one(spool) -> None:  # noqa: F811
    async def finish(data: dict, spool_handle: sp.SpoolHandle | None = None) -> AsyncIterator[PipelineEvent]:
        assert spool_handle is not None and spool_handle.read_bytes() == BODY
        yield PipelineEvent(event=IndexingEvent.PARSING_COMPLETE, data=PipelineEventData(record_id="r1"))
        yield PipelineEvent(event=IndexingEvent.INDEXING_COMPLETE, data=PipelineEventData(record_id="r1"))

    handler, payload, handles, patches = build(spool, finish)
    streamed = spool.open_handle(len(BODY))
    streamed.write(BODY)
    streamed.close_writer()
    connector_stream(handler, payload, patches, {"is_json": False, "data": streamed})
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        async for _ in handler.process_event("newRecord", payload):
            pass
    assert handles == [] and streamed.released and spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_a_full_spool_on_the_connector_stream_is_queue_time(spool) -> None:  # noqa: F811
    from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
    from app.services.messaging.spool_requeue import SpoolFullRequeue

    handler, payload, _handles, patches = build(spool, hang)
    connector_stream(handler, payload, patches, sp.SpoolBudgetFull("spent"))
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with pytest.raises(RequeueWithoutAttempt) as raised:
            async for _ in handler.process_event("newRecord", payload):
                pass
    assert type(raised.value) is SpoolFullRequeue  # the wait that the delivery backstop does not count
    assert raised.value.delay_s == sp.REQUEUE_DELAY_S and spool_files(spool) == []


async def test_a_full_spool_on_the_signed_url_does_not_fall_back_to_the_connector_stream(spool) -> None:  # noqa: F811
    from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt

    handler, payload, _handles, patches = build(spool, hang)
    stream = AsyncMock()
    patches.append(patch.object(handler, "_download_from_signed_url", side_effect=RequeueWithoutAttempt("full")))
    patches.append(patch("app.services.messaging.kafka.handlers.record.make_api_call", stream))
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with pytest.raises(RequeueWithoutAttempt):
            async for _ in handler.process_event("newRecord", payload):
                pass
    stream.assert_not_awaited()


async def test_a_connector_stream_file_is_owned_before_the_next_await(spool) -> None:  # noqa: F811
    """The step after the connector stream (ending the rate-limit wait) can fail; the file and its reservation
    must still go. Kills: taking the handle only after that await."""
    handler, payload, _h, patches = build(spool, hang)
    streamed = spool.open_handle(len(BODY))
    streamed.write(BODY)
    streamed.close_writer()
    connector_stream(handler, payload, patches, {"is_json": False, "data": streamed})
    patches.append(patch("app.services.messaging.kafka.handlers.record.is_deferred", return_value=True))
    patches.append(patch.object(handler, "_end_rate_limit_wait", AsyncMock(side_effect=RuntimeError("store down"))))
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        with pytest.raises(Exception):  # noqa: B017 - the handler wraps the failure in its own error
            async for _ in handler.process_event("newRecord", payload):
                pass
    assert spool_files(spool) == [] and spool.reserved_bytes == 0
