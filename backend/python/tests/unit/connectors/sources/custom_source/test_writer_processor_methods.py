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


async def test_publish_answers_what_was_not_accepted_and_queues_the_rest() -> None:
    out = processor()
    out.messaging_producer.send_message = AsyncMock(side_effect=[True, False, ConnectionError()])
    records = [MagicMock(id=i) for i in "abc"]
    assert await out.publish_record_events([(r, "newRecord") for r in records]) == ["b", "c"]
    out._mark_queued_after_publish.assert_awaited_once_with(["a"])


def test_no_module_here_calls_a_graph_provider() -> None:
    tree = ast.parse(inspect.getsource(graph_writes))
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {
        n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not {n for n in names if "provider" in n.lower() or n in ("txn", "data_store_provider")}
