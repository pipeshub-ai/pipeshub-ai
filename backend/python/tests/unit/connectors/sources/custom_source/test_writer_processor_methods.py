"""``write_transaction`` and ``publish_record_events``, and that the writer module stays behind the transaction store."""
import ast
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.sources.custom_source import graph_writes


def processor(*, explicit: bool = True) -> DataSourceEntitiesProcessor:
    out = DataSourceEntitiesProcessor(MagicMock(), MagicMock(), MagicMock())
    out.messaging_producer = MagicMock()

    @asynccontextmanager
    async def sync_transaction(**_: object) -> AsyncIterator[MagicMock]:
        yield MagicMock(explicit=explicit)

    out._sync_transaction = sync_transaction
    out._record_event = lambda record, event_type: {"eventType": event_type}
    out._mark_queued_after_publish = AsyncMock()
    return out


async def test_write_transaction_needs_a_real_transaction() -> None:
    with pytest.raises(RuntimeError):
        async with processor(explicit=False).write_transaction():
            pytest.fail("nothing may be written")


def _events(ids: str) -> list[tuple[MagicMock, str]]:
    return [(MagicMock(id=i), "newRecord") for i in ids]


async def test_a_group_is_handed_over_once_and_in_order() -> None:
    out = processor()
    out.messaging_producer.send_message = AsyncMock(return_value=True)
    out.messaging_producer.send_messages = AsyncMock(return_value=[True] * 25)
    ids = "abcdefghijklmnopqrstuvwxy"
    assert await out.publish_record_events(_events(ids)) == []
    out.messaging_producer.send_message.assert_not_awaited()
    out.messaging_producer.send_messages.assert_awaited_once_with("record-events", [(i, {"eventType": "newRecord"}) for i in ids])
    out._mark_queued_after_publish.assert_awaited_once_with(list(ids))


@pytest.mark.parametrize("taken", [[True, False, False], [True]], ids=["refused", "not answered"])
async def test_only_what_the_broker_took_is_queued(taken: list[bool]) -> None:
    out = processor()
    out.messaging_producer.send_messages = AsyncMock(return_value=taken)
    assert await out.publish_record_events(_events("abc")) == ["b", "c"]
    out._mark_queued_after_publish.assert_awaited_once_with(["a"])


@pytest.mark.parametrize("answer", [{"return_value": [False] * 3}, {"side_effect": ConnectionError()}], ids=["refused", "down"])
async def test_nothing_is_queued_of_a_group_the_broker_did_not_take(answer: dict) -> None:
    out = processor()
    out.messaging_producer.send_messages = AsyncMock(**answer)
    assert await out.publish_record_events(_events("abc")) == ["a", "b", "c"]
    out._mark_queued_after_publish.assert_not_awaited()


async def test_a_record_without_an_event_does_not_keep_the_others_back() -> None:
    out = processor()
    out.messaging_producer.send_messages = AsyncMock(return_value=[True, True])

    def event(record: MagicMock, _: str) -> dict:
        if record.id == "b":
            raise ValueError
        return {}

    out._record_event = event
    assert await out.publish_record_events(_events("abc")) == ["b"]
    out._mark_queued_after_publish.assert_awaited_once_with(["a", "c"])


def test_no_module_here_calls_a_graph_provider() -> None:
    tree = ast.parse(inspect.getsource(graph_writes))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not {n for n in names if "provider" in n.lower() or n in ("txn", "data_store_provider")}
