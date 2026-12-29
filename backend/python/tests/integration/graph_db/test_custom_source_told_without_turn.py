"""What a write has to tell is told after its source's turn is given back, so messages of two writes can change places.

Environment: NEO4J_IT_URI, ARANGO_IT_URL, PG_CORE_URL, as for the writer's tests.
"""

from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import EventTypes
from app.connectors.sources.custom_source import writer
from app.connectors.sources.custom_source.model import Body, Content, DeleteTarget
from app.core.org_context import for_org
from app.services.messaging.kafka.handlers import record as record_handler
from tests.integration.graph_db.test_custom_source_no_content_reindex import (
    Indexing,
    set_up,
)
from tests.integration.graph_db.test_custom_source_writer import (
    Source,
    as_indexed,
    box,
    doc,
    s,  # noqa: F401 - one source over one store
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.connectors.sources.custom_source.model import Change

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

CONTENT = {"newRecord", "updateRecord"}


class Broker:
    """Takes everything at once; while ``silent``, new content is answered only once ``speaks`` is set."""

    def __init__(self, s: Source) -> None:  # noqa: F811
        self.taken, self.silent, self.speaks = [], False, asyncio.Event()
        s.processor.messaging_producer.send_messages.side_effect = self.send

    async def send(self, _topic: str, messages: list) -> list[bool]:
        if self.silent and any(message["eventType"] in CONTENT for _, message in messages):
            await self.speaks.wait()
        self.taken += [(message["eventType"], message["payload"]) for _, message in messages]
        return [True] * len(messages)

    def content(self) -> list[tuple[str, dict]]:
        return [(event, payload) for event, payload in self.taken if event in CONTENT]


@pytest.fixture
def broker(s: Source) -> Broker:  # noqa: F811
    return Broker(s)


def markdown(external_id: str, version: int) -> Change:
    return dataclasses.replace(
        doc(external_id, "ann", version=version),
        content=Content(title="now", body=Body("text", mime_type="text/markdown", data=f"# {version}")),
    )


async def test_an_event_that_comes_after_that_of_a_later_push_reads_the_item_as_it_is_now(
    s: Source, broker: Broker,  # noqa: F811
) -> None:
    await set_up(s)
    await s.writer.apply(s.ctx, [doc("doc", "ann")])
    await s.writer.apply(s.ctx, [doc("doc", "ann", version=2, text="the text before")])
    await s.writer.apply(s.ctx, [markdown("doc", 3)])
    first, late, last = broker.content()
    assert [event["mimeType"] for _, event in (late, last)] == ["text/plain", "text/markdown"]
    indexing = Indexing(s)
    indexing.fetch.side_effect, indexing.fetch.return_value = None, {"data": b"# 3"}
    read = indexing.handler.event_processor.on_event

    await indexing.handle(*last)
    await indexing.handle(*late)

    assert indexing.raised == []
    seen = [call.args[0]["payload"] for call in read.call_args_list]
    assert [(p["mimeType"], p["recordName"]) for p in seen] == [("text/markdown", "now")] * len(seen)
    assert seen and "the text before" not in str(read.call_args_list)
    await as_indexed(s, "doc", "vrid-doc")
    parsed = indexing.parsed
    await indexing.handle(*first)
    await indexing.handle(*first)
    assert indexing.parsed == parsed, "the first event does nothing once the item is indexed, however often it comes"


@pytest.mark.parametrize("gone", ["deleted", "closed", "removed"])
async def test_an_event_that_comes_after_the_item_or_its_source_went_indexes_nothing(
    s: Source, broker: Broker, gone: str,  # noqa: F811
) -> None:
    await set_up(s)
    await s.writer.apply(s.ctx, [doc("doc", "ann")])
    if gone == "deleted":
        [outcome] = await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 2)])
        assert outcome.error is None
    elif gone == "closed":
        await s.set_source(isActive=False)
    else:
        await s.provider.delete_nodes_and_edges([s.conn], C.APPS.value)
    [(event, payload)] = broker.content()
    indexing = Indexing(s)

    await indexing.handle(event, payload)

    assert (indexing.raised, indexing.parsed) == ([], 0)
    indexing.fetch.assert_not_awaited()
    record = await s.record("doc")
    assert record is None if gone == "deleted" else record["indexingStatus"] != "COMPLETED"


async def _within(source: Source, work: Callable[[], Awaitable[Any]]) -> Any:  # noqa: ANN401
    """``work`` for the source's organization, in a context of its own as every request has."""

    async def bound() -> Any:  # noqa: ANN401
        with for_org(source.org, job="custom-source-test"):
            return await work()

    return await asyncio.create_task(bound(), context=contextvars.Context())


async def test_pushes_that_wait_for_the_broker_hold_up_no_removal(
    s: Source, broker: Broker, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    """As many pushes as a process has turns for all organizations; then a removal in one more, and in one of theirs."""
    monkeypatch.setattr(s.writer, "_turns", writer.Turns(writer._PG_CONNECTIONS))
    monkeypatch.setattr(writer, "_AFTER_SECONDS", 200.0)  # the pushes wait until the broker speaks, however slow the host
    others = [Source(s.provider) for _ in range(writer._PG_CONNECTIONS)]
    waiting = []

    async def push(source: Source, *names: str) -> None:
        for outcome in await s.writer.apply(source.ctx, [box("box"), *(doc(name, "ann") for name in names)]):
            assert outcome.error is None, outcome

    async def removed(source: Source) -> float:
        started = time.monotonic()
        async with asyncio.timeout(5):
            [outcome] = await s.writer.delete(source.ctx, [DeleteTarget("item", "gone", 2)])
        took = time.monotonic() - started
        assert outcome.error is None and await source.record("gone") is None
        return took

    async def saved(source: Source) -> None:
        while await source.record("new") is None:  # noqa: ASYNC110
            await asyncio.sleep(0.05)

    try:
        for other in others:
            await _within(other, other.seed)
        for source in (s, *others):
            await _within(source, lambda source=source: push(source, "gone"))
        broker.silent = True
        waiting = [asyncio.create_task(_within(source, lambda source=source: push(source, "new"))) for source in others]
        async with asyncio.timeout(60):
            for source in others:
                await _within(source, lambda source=source: saved(source))
        for source in (s, others[0]):
            took = await _within(source, lambda source=source: removed(source))
            assert not any(push.done() for push in waiting), "the pushes were to be waiting still"
            print(f"MEASURED removal beside {len(waiting)} waiting pushes: {took:.2f} s")
        broker.speaks.set()
        await asyncio.gather(*waiting)
    finally:
        broker.speaks.set()
        await asyncio.gather(*waiting, return_exceptions=True)
        for other in others:
            await _within(other, other.clean)


async def test_a_delete_event_that_comes_after_the_item_was_pushed_again_takes_only_the_old_text(
    s: Source, broker: Broker, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(record_handler, "EMPTY_CONFIRM_DELAY_SECONDS", 0)
    await set_up(s)
    await s.writer.apply(s.ctx, [doc("doc", "ann")])
    await as_indexed(s, "doc", "vrid-old")
    [outcome] = await s.writer.delete(s.ctx, [DeleteTarget("item", "doc", 2)])
    assert outcome.error is None
    [outcome] = await s.writer.apply(s.ctx, [dataclasses.replace(doc("doc", "ann", version=3, text="new"), restore_of=2)])
    assert outcome.error is None
    await as_indexed(s, "doc", "vrid-new")
    [(event, payload)] = [(event, payload) for event, payload in broker.taken if event == EventTypes.DELETE_RECORD.value]
    indexing, removed, entities = Indexing(s), AsyncMock(), AsyncMock()
    indexing.handler.event_processor.processor.indexing_pipeline = SimpleNamespace(bulk_delete_embeddings=removed)
    monkeypatch.setattr(indexing.handler, "_entity_vector_store", lambda: entities)
    monkeypatch.setattr(indexing.handler, "_hand_over_shared_copy", AsyncMock())
    monkeypatch.setattr(indexing.handler, "_redact_conversations", AsyncMock())

    await indexing.handle(event, payload)

    assert indexing.raised == []
    removed.assert_awaited_once_with(["vrid-old"], org_id=s.org)
    entities.delete_entity.assert_not_awaited()
    record = await s.record("doc")
    assert (record["virtualRecordId"], record["indexingStatus"]) == ("vrid-new", "COMPLETED")
